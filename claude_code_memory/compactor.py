"""Deterministic AST-aware context compactor for Python and TypeScript/JS."""

from __future__ import annotations

import ast
import math
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


def estimate_tokens(text: str) -> int:
    """Deterministically estimate LLM token count (~4 chars/token)."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


def _first_docstring_line(node: ast.AST) -> str | None:
    doc = ast.get_docstring(node, clean=True)
    if not doc:
        return None
    first = doc.strip().splitlines()[0].strip()
    return first[:140] + ("..." if len(first) > 140 else "")


@dataclass(frozen=True, slots=True)
class CompactionResult:
    """Measured output and savings from AST context compaction."""

    language: str
    compacted_text: str
    original_chars: int
    compacted_chars: int
    original_tokens: int
    compacted_tokens: int
    char_reduction_pct: float
    token_reduction_pct: float
    symbols_kept: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize compaction metrics and text to a dictionary."""
        return asdict(self)


class ASTCompactor:
    """Extracts structural signatures, imports, and docstrings while stripping body noise."""

    SUPPORTED_EXTENSIONS: dict[str, str] = {
        ".py": "python",
        ".pyi": "python",
        ".ts": "typescript",
        ".tsx": "typescript",
        ".js": "javascript",
        ".jsx": "javascript",
        ".mjs": "javascript",
    }

    def detect_language(self, path: str | Path) -> str:
        """Infer language from file extension."""
        ext = Path(path).suffix.lower()
        return self.SUPPORTED_EXTENSIONS.get(ext, "text")

    def compact_file(
        self, path: str | Path, *, language: str | None = None
    ) -> CompactionResult:
        """Read a source file and return its compacted representation and savings."""
        file_path = Path(path)
        source = file_path.read_text(encoding="utf-8", errors="replace")
        lang = language or self.detect_language(file_path)
        return self.compact_source(source, language=lang)

    def compact_source(self, source: str, *, language: str = "python") -> CompactionResult:
        """Compact source code for the specified language."""
        lang = language.lower().strip()
        if lang in ("python", "py"):
            compacted, symbols = self._compact_python(source)
            norm_lang = "python"
        elif lang in ("typescript", "ts", "tsx", "javascript", "js", "jsx"):
            compacted, symbols = self._compact_ts_js(source)
            norm_lang = "typescript" if lang in ("typescript", "ts", "tsx") else "javascript"
        else:
            compacted, symbols = self._compact_generic(source)
            norm_lang = lang or "text"

        orig_chars = len(source)
        comp_chars = len(compacted)
        orig_tokens = estimate_tokens(source)
        comp_tokens = estimate_tokens(compacted)

        char_red = (
            round((1.0 - (comp_chars / orig_chars)) * 100.0, 2) if orig_chars > 0 else 0.0
        )
        tok_red = (
            round((1.0 - (comp_tokens / orig_tokens)) * 100.0, 2)
            if orig_tokens > 0
            else 0.0
        )

        return CompactionResult(
            language=norm_lang,
            compacted_text=compacted,
            original_chars=orig_chars,
            compacted_chars=comp_chars,
            original_tokens=orig_tokens,
            compacted_tokens=comp_tokens,
            char_reduction_pct=char_red,
            token_reduction_pct=tok_red,
            symbols_kept=symbols,
        )

    def compact_directory(
        self,
        root: str | Path,
        *,
        extensions: tuple[str, ...] = (".py", ".ts", ".tsx"),
        max_files: int = 25,
    ) -> dict[str, Any]:
        """Compact matching source files under a directory and aggregate savings."""
        root_path = Path(root)
        files = sorted(
            p
            for p in root_path.rglob("*")
            if p.is_file()
            and p.suffix.lower() in extensions
            and not any(
                part.startswith(".") or part in ("node_modules", "__pycache__", "venv", ".venv")
                for part in p.parts
            )
        )[:max_files]

        results: list[dict[str, Any]] = []
        total_orig_chars = 0
        total_comp_chars = 0
        total_orig_tokens = 0
        total_comp_tokens = 0

        for file_path in files:
            res = self.compact_file(file_path)
            rel = str(file_path.relative_to(root_path)).replace("\\", "/")
            total_orig_chars += res.original_chars
            total_comp_chars += res.compacted_chars
            total_orig_tokens += res.original_tokens
            total_comp_tokens += res.compacted_tokens
            results.append({"file": rel, **res.to_dict()})

        agg_char_red = (
            round((1.0 - (total_comp_chars / total_orig_chars)) * 100.0, 2)
            if total_orig_chars > 0
            else 0.0
        )
        agg_tok_red = (
            round((1.0 - (total_comp_tokens / total_orig_tokens)) * 100.0, 2)
            if total_orig_tokens > 0
            else 0.0
        )
        return {
            "root": str(root_path),
            "files_compacted": len(results),
            "original_chars": total_orig_chars,
            "compacted_chars": total_comp_chars,
            "original_tokens": total_orig_tokens,
            "compacted_tokens": total_comp_tokens,
            "char_reduction_pct": agg_char_red,
            "token_reduction_pct": agg_tok_red,
            "files": results,
        }

    def _compact_python(self, source: str) -> tuple[str, int]:
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return self._compact_generic(source)

        lines: list[str] = []
        symbols = 0

        mod_doc = _first_docstring_line(tree)
        if mod_doc:
            lines.append(f'"""{mod_doc}"""')

        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                lines.append(ast.unparse(node))
            elif isinstance(node, ast.AnnAssign):
                target = ast.unparse(node.target)
                ann = ast.unparse(node.annotation)
                lines.append(f"{target}: {ann}")
                symbols += 1
            elif isinstance(node, ast.Assign):
                targets = ", ".join(ast.unparse(t) for t in node.targets)
                if any(
                    isinstance(t, ast.Name) and t.id.isupper() for t in node.targets
                ):
                    val = ast.unparse(node.value)
                    if len(val) > 60:
                        val = val[:57] + "..."
                    lines.append(f"{targets} = {val}")
                    symbols += 1
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                lines.append(self._format_py_func(node, indent=""))
                symbols += 1
            elif isinstance(node, ast.ClassDef):
                class_block, method_count = self._format_py_class(node)
                lines.append(class_block)
                symbols += 1 + method_count

        output = "\n".join(line for line in lines if line.strip())
        return output + ("\n" if output else ""), symbols

    def _format_py_func(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        *,
        indent: str,
    ) -> str:
        out: list[str] = []
        for dec in node.decorator_list:
            out.append(f"{indent}@{ast.unparse(dec)}")
        prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
        args_str = ast.unparse(node.args)
        ret = f" -> {ast.unparse(node.returns)}" if node.returns else ""
        sig = f"{indent}{prefix} {node.name}({args_str}){ret}:"
        doc = _first_docstring_line(node)
        if doc:
            out.append(sig)
            out.append(f'{indent}    """{doc}"""')
            out.append(f"{indent}    ...")
        else:
            out.append(f"{sig} ...")
        return "\n".join(out)

    def _format_py_class(self, node: ast.ClassDef) -> tuple[str, int]:
        out: list[str] = []
        for dec in node.decorator_list:
            out.append(f"@{ast.unparse(dec)}")
        bases = [ast.unparse(b) for b in node.bases]
        keywords = [f"{kw.arg}={ast.unparse(kw.value)}" for kw in node.keywords if kw.arg]
        header_args = ", ".join([*bases, *keywords])
        header = f"class {node.name}({header_args}):" if header_args else f"class {node.name}:"
        out.append(header)

        doc = _first_docstring_line(node)
        if doc:
            out.append(f'    """{doc}"""')

        method_count = 0
        for item in node.body:
            if isinstance(item, ast.AnnAssign):
                out.append(f"    {ast.unparse(item.target)}: {ast.unparse(item.annotation)}")
            elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.append(self._format_py_func(item, indent="    "))
                method_count += 1

        if len(out) == 1 or (doc and len(out) == 2 and method_count == 0):
            out.append("    ...")

        return "\n".join(out), method_count

    def _compact_ts_js(self, source: str) -> tuple[str, int]:
        """Structural signature extractor for TypeScript and JavaScript."""
        out: list[str] = []
        symbols = 0
        lines = source.splitlines()
        i = 0
        n = len(lines)

        sig_re = re.compile(
            r"^\s*(?:export\s+(?:default\s+)?)?"
            r"(?:declare\s+)?(?:abstract\s+)?"
            r"(?:async\s+)?(?:function\b|class\b|interface\b|type\b|enum\b|const\s+\w+\s*=\s*(?:async\s+)?\()"
        )
        import_re = re.compile(r"^\s*import\b")
        method_re = re.compile(
            r"^\s*(?:(?:public|private|protected|static|readonly|async|\*)\s+)*[a-zA-Z_$][\w$]*\s*(?:<[^>]+>)?\s*\([^;]*\)\s*(?::[^{;]+)?\{"
        )

        while i < n:
            line = lines[i]
            stripped = line.strip()

            if not stripped or stripped.startswith("//"):
                i += 1
                continue

            if stripped.startswith("/**"):
                doc_lines = [stripped]
                while i + 1 < n and "*/" not in lines[i]:
                    i += 1
                    doc_lines.append(lines[i].strip())
                if len(doc_lines) <= 3:
                    out.append(" ".join(doc_lines))
                else:
                    out.append(f"{doc_lines[0]} {doc_lines[1].lstrip('* ')} */")
                i += 1
                continue

            if import_re.match(line):
                stmt = [stripped]
                while ";" not in lines[i] and "from " not in lines[i] and i + 1 < n:
                    i += 1
                    stmt.append(lines[i].strip())
                out.append(" ".join(stmt))
                i += 1
                continue

            if sig_re.match(line):
                symbols += 1
                if re.search(r"\b(interface|type|enum)\b", line):
                    block, end_idx = self._collect_brace_block(lines, i)
                    out.append(block)
                    i = end_idx + 1
                    continue

                if re.search(r"\bclass\b", line):
                    out.append(line.rstrip())
                    depth = line.count("{") - line.count("}")
                    i += 1
                    while i < n and depth > 0:
                        cur = lines[i]
                        if method_re.match(cur):
                            sig_only = cur.split("{", 1)[0].rstrip()
                            out.append(f"{sig_only} {{ /* ... */ }}")
                            symbols += 1
                            depth += cur.count("{") - cur.count("}")
                            inner_depth = cur.count("{") - cur.count("}")
                            while inner_depth > 0 and i + 1 < n:
                                i += 1
                                inner_depth += lines[i].count("{") - lines[i].count("}")
                                depth += lines[i].count("{") - lines[i].count("}")
                        else:
                            depth += cur.count("{") - cur.count("}")
                        i += 1
                    out.append("}")
                    continue

                sig_only = line.split("{", 1)[0].rstrip()
                out.append(f"{sig_only} {{ /* ... */ }}")
                depth = line.count("{") - line.count("}")
                while depth > 0 and i + 1 < n:
                    i += 1
                    depth += lines[i].count("{") - lines[i].count("}")
                i += 1
                continue

            i += 1

        result = "\n".join(out)
        return result + ("\n" if result else ""), symbols

    @staticmethod
    def _collect_brace_block(lines: list[str], start: int) -> tuple[str, int]:
        collected = [lines[start].rstrip()]
        depth = lines[start].count("{") - lines[start].count("}")
        idx = start
        while depth > 0 and idx + 1 < len(lines):
            idx += 1
            collected.append(lines[idx].rstrip())
            depth += lines[idx].count("{") - lines[idx].count("}")
        return "\n".join(collected), idx

    @staticmethod
    def _compact_generic(source: str) -> tuple[str, int]:
        kept = [
            line.rstrip()
            for line in source.splitlines()
            if line.strip() and not line.strip().startswith(("#", "//"))
        ]
        result = "\n".join(kept[:80])
        return result + ("\n" if result else ""), len(kept[:80])
