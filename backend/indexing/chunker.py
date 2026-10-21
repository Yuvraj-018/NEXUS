from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from tree_sitter import Node

from core.config import get_settings
from indexing.ast_parser import LanguageSpec, node_text, parse, unwrap

_IDENTIFIER_TYPES = frozenset({
    "identifier", "type_identifier", "field_identifier", "property_identifier",
    "private_property_identifier", "shorthand_property_identifier",
})
_COMMENT_MARKERS = re.compile(r"^\s*(/\*\*?|\*/|\*|//+|#+)\s?")
_COMMENT_TAIL = re.compile(r"\s*\*/\s*$")


@dataclass
class CodeChunk:
    chunk_id: str
    repo_full_name: str
    file_path: str
    language: str
    node_type: str  # "function", "class", "method", "module_level"
    name: str  # display name; split functions carry a "[part_k_of_n]" suffix
    symbol: str  # bare identifier, identical across the parts of a split function
    content: str
    start_line: int
    end_line: int
    docstring: str | None
    imports: list[str]
    parent_class: str | None
    calls: list[str]
    member_calls: list[str] = field(default_factory=list)  # subset of calls only ever made as obj.name(...)


@dataclass
class ImportInfo:
    module: str
    symbols: list[str] = field(default_factory=list)


@dataclass
class FileExtraction:
    chunks: list[CodeChunk]
    imports: list[ImportInfo]
    has_syntax_errors: bool


def estimate_tokens(text: str) -> int:
    return int(len(text.split()) * 1.3)


def make_chunk_id(repo_full_name: str, file_path: str, node_type: str, parent: str | None, name: str) -> str:
    key = "\x00".join([repo_full_name, file_path, node_type, parent or "", name])
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


class _FileChunker:
    def __init__(self, repo_full_name: str, file_path: str, source: str, spec: LanguageSpec) -> None:
        self.repo = repo_full_name
        self.path = file_path
        self.spec = spec
        self.source_bytes = source.encode("utf-8")
        self.lines = source.split("\n")
        self.max_tokens = get_settings().max_chunk_tokens
        self.chunks: list[CodeChunk] = []
        self.consumed_rows: list[tuple[int, int]] = []
        self.import_modules: list[str] = []

    # ---- helpers ---------------------------------------------------------------

    def _text(self, start_row: int, end_row: int) -> str:
        return "\n".join(self.lines[start_row:end_row + 1])

    def _leading_comments(self, node: Node) -> list[Node]:
        comments: list[Node] = []
        expected_row = node.start_point.row
        sibling = node.prev_named_sibling
        while sibling is not None and sibling.type in self.spec.comment_types and sibling.end_point.row >= expected_row - 1:
            comments.insert(0, sibling)
            expected_row = sibling.start_point.row
            sibling = sibling.prev_named_sibling
        return comments

    def _start_row(self, outer: Node) -> int:
        comments = self._leading_comments(outer)
        return comments[0].start_point.row if comments else outer.start_point.row

    def _docstring(self, outer: Node, inner: Node) -> str | None:
        if self.spec.name == "python":
            body = inner.child_by_field_name("body")
            first = body.named_children[0] if body is not None and body.named_children else None
            if first is not None and first.type == "expression_statement" and first.named_children \
                    and first.named_children[0].type == "string":
                raw = node_text(first.named_children[0])
                return raw.lstrip("rRbBuUfF").strip("'\"").strip() or None
            return None
        comments = self._leading_comments(outer)
        if not comments:
            return None
        cleaned = [_COMMENT_TAIL.sub("", _COMMENT_MARKERS.sub("", line)).rstrip() for c in comments for line in node_text(c).splitlines()]
        text = "\n".join(line for line in cleaned if line.strip() and line.strip() != "/").strip()
        return text or None

    def _callee_name(self, call: Node) -> tuple[str | None, bool]:
        """(callee identifier, whether it was invoked through a receiver like obj.name())."""
        if call.type == "method_invocation":
            name = node_text(call.child_by_field_name("name")) or None
            return name, call.child_by_field_name("object") is not None
        else:
            callee = (
                call.child_by_field_name("function")
                or call.child_by_field_name("constructor")
                or call.child_by_field_name("type")
            )
        if callee is None:
            return None, False
        if callee.type in _IDENTIFIER_TYPES:
            return node_text(callee), False
        if callee.type == "generic_type" and callee.named_children:
            return node_text(callee.named_children[0]).split(".")[-1], False
        last: Node | None = None
        for n in _walk(callee):
            if n.type in _IDENTIFIER_TYPES:
                last = n
        is_member = call.type in {"call", "call_expression"}
        return (node_text(last) if last is not None else None), is_member

    def _calls(self, nodes: list[Node], skip: list[Node] | None = None) -> tuple[list[str], list[str]]:
        skip_ranges = {(s.start_byte, s.end_byte) for s in (skip or [])}
        found: dict[str, None] = {}
        bare: set[str] = set()
        for root in nodes:
            for n in _walk(root, skip_ranges):
                if n.type in self.spec.call_types:
                    name, is_member = self._callee_name(n)
                    if name:
                        found[name] = None
                        if not is_member:
                            bare.add(name)
        return list(found), [name for name in found if name not in bare]

    def _add(
        self, *, node_type: str, name: str, symbol: str, start_row: int, end_row: int,
        docstring: str | None, parent: str | None, calls: tuple[list[str], list[str]], content: str | None = None,
    ) -> None:
        self.chunks.append(CodeChunk(
            chunk_id="",
            repo_full_name=self.repo,
            file_path=self.path,
            language=self.spec.name,
            node_type=node_type,
            name=name,
            symbol=symbol,
            content=content if content is not None else self._text(start_row, end_row),
            start_line=start_row + 1,
            end_line=end_row + 1,
            docstring=docstring,
            imports=self.import_modules,
            parent_class=parent,
            calls=calls[0],
            member_calls=calls[1],
        ))

    def _group(self, nodes: list[Node], budget: int) -> list[list[Node]]:
        groups: list[list[Node]] = []
        current: list[Node] = []
        used = 0
        for n in nodes:
            cost = estimate_tokens(self._text(n.start_point.row, n.end_point.row))
            if current and used + cost > budget:
                groups.append(current)
                current, used = [], 0
            current.append(n)
            used += cost
        if current:
            groups.append(current)
        return groups

    # ---- definitions -----------------------------------------------------------

    def _emit_definition(
        self, outer: Node, inner: Node, body: Node | None, name: str, node_type: str,
        parent: str | None, start_row: int | None = None,
    ) -> None:
        start = self._start_row(outer) if start_row is None else start_row
        end = outer.end_point.row
        docstring = self._docstring(outer, inner)
        content = self._text(start, end)
        statements = list(body.named_children) if body is not None else []
        if estimate_tokens(content) <= self.max_tokens or len(statements) < 2:
            self._add(node_type=node_type, name=name, symbol=name, start_row=start, end_row=end,
                      docstring=docstring, parent=parent, calls=self._calls([inner]))
            return
        # Oversized function: split between top-level statements of its body (if/try/loop blocks
        # stay intact), so each part is still a syntactically coherent region of the function.
        header_rows = statements[0].start_point.row - start
        groups = self._group(statements, max(self.max_tokens - header_rows * 4, self.max_tokens // 2))
        total = len(groups)
        for i, group in enumerate(groups):
            part_start = start if i == 0 else group[0].start_point.row
            part_end = end if i == total - 1 else group[-1].end_point.row
            self._add(
                node_type=node_type, name=f"{name}[part_{i + 1}_of_{total}]", symbol=name,
                start_row=part_start, end_row=part_end, docstring=docstring if i == 0 else None,
                parent=parent, calls=self._calls(group),
            )

    def _function(self, outer: Node, inner: Node, parent: str | None) -> bool:
        name = node_text(inner.child_by_field_name("name"))
        if not name:
            return False
        node_type = "method" if parent else "function"
        if inner.type == "method_declaration" and self.spec.name == "go":
            parent, node_type = self._go_receiver(inner), "method"
        self._emit_definition(outer, inner, inner.child_by_field_name("body"), name, node_type, parent)
        return True

    def _go_receiver(self, method: Node) -> str | None:
        receiver = method.child_by_field_name("receiver")
        if receiver is None:
            return None
        for n in _walk(receiver):
            if n.type == "type_identifier":
                return node_text(n)
        return None

    def _members(self, body: Node | None) -> Iterator[Node]:
        if body is None:
            return
        for member in body.named_children:
            if member.type in self.spec.member_container_types:
                yield from member.named_children
            else:
                yield member

    def _class(self, outer: Node, inner: Node, parent: str | None) -> bool:
        name = node_text(inner.child_by_field_name("name"))
        if not name:
            return False
        methods: list[tuple[Node, Node]] = []
        nested: list[tuple[Node, Node]] = []
        for member in self._members(inner.child_by_field_name("body")):
            m_inner = unwrap(member, self.spec)
            if m_inner.type in self.spec.method_types:
                methods.append((member, m_inner))
            elif m_inner.type in self.spec.class_types:
                nested.append((member, m_inner))

        start, end = self._start_row(outer), outer.end_point.row
        excluded = sorted(
            (self._start_row(m), m.end_point.row, node_text(i.child_by_field_name("name")) or "<anonymous>")
            for m, i in methods + nested
        )
        # Class skeleton: fields, decorators and signatures stay; member bodies become one-line
        # pointers, since each member is indexed as its own chunk.
        skeleton: list[str] = []
        row = start
        if any(ex_start <= inner.start_point.row for ex_start, _, _ in excluded):
            excluded = []  # members share the header line; keep the class text verbatim
        for ex_start, ex_end, ex_name in excluded:
            skeleton.extend(self.lines[row:ex_start])
            line = self.lines[ex_start] if ex_start < len(self.lines) else ""
            indent = line[: len(line) - len(line.lstrip())]
            skeleton.append(f"{indent}... {ex_name} (L{ex_start + 1}-L{ex_end + 1})")
            row = ex_end + 1
        skeleton.extend(self.lines[row:end + 1])

        self._add(
            node_type="class", name=name, symbol=name, start_row=start, end_row=end,
            docstring=self._docstring(outer, inner), parent=parent,
            calls=self._calls([inner], skip=[m for m, _ in methods + nested]),
            content="\n".join(skeleton),
        )
        for member, m_inner in methods:
            self._function(member, m_inner, parent=name)
        for member, m_inner in nested:
            self._class(member, m_inner, parent=name)
        return True

    def _variable_functions(self, outer: Node, inner: Node) -> bool:
        declarators = []
        for decl in inner.named_children:
            value = decl.child_by_field_name("value")
            if decl.type == "variable_declarator" and value is not None and value.type in self.spec.function_value_types:
                declarators.append((decl, value))
        if not declarators:
            return False
        for decl, value in declarators:
            name = node_text(decl.child_by_field_name("name"))
            if not name:
                continue
            start = None if len(declarators) == 1 else decl.start_point.row
            target = outer if len(declarators) == 1 else decl
            self._emit_definition(target, value, value.child_by_field_name("body"), name, "function", None, start)
        return True

    def _go_types(self, outer: Node, inner: Node) -> bool:
        specs = [c for c in inner.named_children if c.type in self.spec.type_spec_types]
        if not specs:
            return False
        for spec_node in specs:
            name = node_text(spec_node.child_by_field_name("name"))
            target = outer if len(specs) == 1 else spec_node
            start = self._start_row(target)
            self._add(node_type="class", name=name, symbol=name, start_row=start, end_row=target.end_point.row,
                      docstring=self._docstring(target, spec_node), parent=None, calls=([], []))
        return True

    def _top_level(self, node: Node) -> bool:
        inner = unwrap(node, self.spec)
        if inner.type in self.spec.class_types:
            if self.spec.name == "go":
                return self._go_types(node, inner)
            return self._class(node, inner, parent=None)
        if inner.type in self.spec.function_types:
            return self._function(node, inner, parent=None)
        if inner.type in self.spec.variable_decl_types:
            return self._variable_functions(node, inner)
        return False

    # ---- imports ---------------------------------------------------------------

    def _imports(self, root: Node) -> list[ImportInfo]:
        result: list[ImportInfo] = []
        for node in root.named_children:
            node = unwrap(node, self.spec)
            if node.type not in self.spec.import_types:
                continue
            lang = self.spec.name
            if lang == "python":
                if node.type == "import_statement":
                    for child in node.named_children:
                        target = child.child_by_field_name("name") if child.type == "aliased_import" else child
                        result.append(ImportInfo(node_text(target)))
                elif node.type == "import_from_statement":
                    module = node_text(node.child_by_field_name("module_name"))
                    names = []
                    for child in node.children_by_field_name("name"):
                        target = child.child_by_field_name("name") if child.type == "aliased_import" else child
                        names.append(node_text(target))
                    if any(c.type == "wildcard_import" for c in node.named_children):
                        names.append("*")
                    result.append(ImportInfo(module, names))
            elif lang in {"javascript", "typescript", "tsx"}:
                module = node_text(node.child_by_field_name("source")).strip("'\"`")
                names = [
                    node_text(n.child_by_field_name("name") or n) for n in _walk(node)
                    if n.type == "import_specifier"
                    or (n.type == "identifier" and n.parent is not None and n.parent.type in {"import_clause", "namespace_import"})
                ]
                result.append(ImportInfo(module, names))
            elif lang == "go":
                for spec_node in (n for n in _walk(node) if n.type == "import_spec"):
                    path = node_text(spec_node.child_by_field_name("path")).strip('"`')
                    alias = node_text(spec_node.child_by_field_name("name"))
                    result.append(ImportInfo(path, [alias or path.rsplit("/", 1)[-1]]))
            elif lang == "java":
                target = next((c for c in node.named_children if c.type in {"scoped_identifier", "identifier"}), None)
                full = node_text(target)
                if any(c.type == "asterisk" for c in node.named_children):
                    result.append(ImportInfo(full, ["*"]))
                elif "." in full:
                    module, _, symbol = full.rpartition(".")
                    result.append(ImportInfo(module, [symbol]))
        return result

    # ---- module level ----------------------------------------------------------

    def _module_level(self, nodes: list[Node]) -> None:
        if not nodes:
            return
        name = PurePosixPath(self.path).name
        groups = self._group(nodes, self.max_tokens)
        total = len(groups)
        for i, group in enumerate(groups):
            content = "\n".join(self._text(n.start_point.row, n.end_point.row) for n in group)
            if not content.strip():
                continue
            self._add(
                node_type="module_level",
                name=name if total == 1 else f"{name}[part_{i + 1}_of_{total}]",
                symbol=name,
                start_row=group[0].start_point.row,
                end_row=group[-1].end_point.row,
                docstring=None,
                parent=None,
                calls=self._calls(group),
                content=content,
            )

    def run(self) -> FileExtraction:
        tree = parse(self.source_bytes, self.spec)
        root = tree.root_node
        imports = self._imports(root)
        self.import_modules = [i.module for i in imports]

        leftovers: list[Node] = []
        for child in root.named_children:
            before = len(self.chunks)
            if self._top_level(child):
                if len(self.chunks) > before:
                    self.consumed_rows.append((self._start_row(child), child.end_point.row))
            else:
                leftovers.append(child)
        leftovers = [
            n for n in leftovers
            if not any(s <= n.start_point.row and n.end_point.row <= e for s, e in self.consumed_rows)
        ]
        self._module_level(leftovers)

        seen: Counter[str] = Counter()
        for chunk in self.chunks:
            base = make_chunk_id(self.repo, self.path, chunk.node_type, chunk.parent_class, chunk.name)
            seen[base] += 1
            # Same-named definitions in one file (Java overloads, conditional redefinitions) stay distinct.
            chunk.chunk_id = base if seen[base] == 1 else make_chunk_id(
                self.repo, self.path, chunk.node_type, chunk.parent_class, f"{chunk.name}#{seen[base]}"
            )
        return FileExtraction(self.chunks, imports, root.has_error)


def _walk(root: Node, skip_ranges: set[tuple[int, int]] | None = None) -> Iterator[Node]:
    stack = [root]
    while stack:
        node = stack.pop()
        if skip_ranges and (node.start_byte, node.end_byte) in skip_ranges:
            continue
        yield node
        stack.extend(reversed(node.named_children))


def extract_chunks(repo_full_name: str, file_path: str, source_code: str, spec: LanguageSpec) -> FileExtraction:
    return _FileChunker(repo_full_name, file_path, source_code, spec).run()
