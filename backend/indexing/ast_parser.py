from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath

import tree_sitter_go as tsgo
import tree_sitter_java as tsjava
import tree_sitter_javascript as tsjavascript
import tree_sitter_python as tspython
import tree_sitter_typescript as tstypescript
from tree_sitter import Language, Node, Parser, Tree

from core.exceptions import ParseError

_PY = Language(tspython.language())
_JS = Language(tsjavascript.language())
_TS = Language(tstypescript.language_typescript())
_TSX = Language(tstypescript.language_tsx())
_GO = Language(tsgo.language())
_JAVA = Language(tsjava.language())

LANGUAGE_MAP: dict[str, Language] = {
    ".py": _PY,
    ".js": _JS,
    ".jsx": _JS,
    ".mjs": _JS,
    ".cjs": _JS,
    ".ts": _TS,
    ".tsx": _TSX,
    ".go": _GO,
    ".java": _JAVA,
}


@dataclass(frozen=True)
class LanguageSpec:
    """CST node types that carry semantic meaning for chunking, per grammar."""

    name: str
    language: Language
    function_types: frozenset[str]
    class_types: frozenset[str]
    method_types: frozenset[str]
    call_types: frozenset[str]
    import_types: frozenset[str]
    # Nodes that wrap a definition (decorators, `export`); the inner node lives in `definition`/`declaration`.
    wrapper_types: frozenset[str]
    comment_types: frozenset[str]
    # JS/TS `const handler = () => {}` — a function bound through a variable declaration.
    variable_decl_types: frozenset[str] = field(default_factory=frozenset)
    function_value_types: frozenset[str] = field(default_factory=frozenset)
    # Containers inside a class body that hold more members (Java enum body declarations).
    member_container_types: frozenset[str] = field(default_factory=frozenset)
    # Go: `type X struct{}` lives under a type_declaration with one or more specs.
    type_spec_types: frozenset[str] = field(default_factory=frozenset)


_JS_COMMON = dict(
    function_types=frozenset({"function_declaration", "generator_function_declaration"}),
    method_types=frozenset({"method_definition"}),
    call_types=frozenset({"call_expression", "new_expression"}),
    import_types=frozenset({"import_statement"}),
    wrapper_types=frozenset({"export_statement"}),
    comment_types=frozenset({"comment"}),
    variable_decl_types=frozenset({"lexical_declaration", "variable_declaration"}),
    function_value_types=frozenset({"arrow_function", "function_expression", "function", "generator_function"}),
)

_TS_CLASSES = frozenset({
    "class_declaration", "abstract_class_declaration", "interface_declaration",
    "enum_declaration", "type_alias_declaration",
})

SPECS: dict[str, LanguageSpec] = {
    "python": LanguageSpec(
        name="python",
        language=_PY,
        function_types=frozenset({"function_definition", "async_function_definition"}),
        class_types=frozenset({"class_definition"}),
        method_types=frozenset({"function_definition", "async_function_definition"}),
        call_types=frozenset({"call"}),
        import_types=frozenset({"import_statement", "import_from_statement", "future_import_statement"}),
        wrapper_types=frozenset({"decorated_definition"}),
        comment_types=frozenset({"comment"}),
    ),
    "javascript": LanguageSpec(name="javascript", language=_JS, class_types=frozenset({"class_declaration"}), **_JS_COMMON),
    "typescript": LanguageSpec(name="typescript", language=_TS, class_types=_TS_CLASSES, **_JS_COMMON),
    "tsx": LanguageSpec(name="tsx", language=_TSX, class_types=_TS_CLASSES, **_JS_COMMON),
    "go": LanguageSpec(
        name="go",
        language=_GO,
        function_types=frozenset({"function_declaration", "method_declaration"}),
        class_types=frozenset({"type_declaration"}),
        method_types=frozenset(),
        call_types=frozenset({"call_expression"}),
        import_types=frozenset({"import_declaration"}),
        wrapper_types=frozenset(),
        comment_types=frozenset({"comment"}),
        type_spec_types=frozenset({"type_spec", "type_alias"}),
    ),
    "java": LanguageSpec(
        name="java",
        language=_JAVA,
        function_types=frozenset(),
        class_types=frozenset({
            "class_declaration", "interface_declaration", "enum_declaration",
            "record_declaration", "annotation_type_declaration",
        }),
        method_types=frozenset({"method_declaration", "constructor_declaration", "compact_constructor_declaration"}),
        call_types=frozenset({"method_invocation", "object_creation_expression"}),
        import_types=frozenset({"import_declaration"}),
        wrapper_types=frozenset(),
        comment_types=frozenset({"line_comment", "block_comment"}),
        member_container_types=frozenset({"enum_body_declarations"}),
    ),
}

_EXT_TO_SPEC: dict[str, str] = {
    ".py": "python", ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "tsx", ".go": "go", ".java": "java",
}


def spec_for_path(path: str) -> LanguageSpec | None:
    key = _EXT_TO_SPEC.get(PurePosixPath(path).suffix.lower())
    return SPECS[key] if key else None


def parse(source: bytes, spec: LanguageSpec) -> Tree:
    try:
        return Parser(spec.language).parse(source)
    except (ValueError, TypeError) as exc:
        raise ParseError(f"tree-sitter failed to parse {spec.name} source: {exc}") from exc


def node_text(node: Node | None) -> str:
    if node is None or node.text is None:
        return ""
    return node.text.decode("utf-8", errors="replace")


def unwrap(node: Node, spec: LanguageSpec) -> Node:
    """Peel decorator/export wrappers to reach the definition they wrap."""
    while node.type in spec.wrapper_types:
        inner = node.child_by_field_name("definition") or node.child_by_field_name("declaration")
        if inner is None:
            return node
        node = inner
    return node
