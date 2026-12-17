"""Build-time Telethon AST tree-shaker for Docker images.

Usage:
    python3 -m bridge._slim_telethon /opt/dist-packages/telethon /stage/app/bridge

Safe static optimizations applied at image build time:
1. Prune unreferenced `TLRequest` classes from `telethon/tl/functions/**.py` and
   drop their entries from `telethon/tl/alltlobjects.py`.
2. Compact `telethon/errors/rpcerrorlist.py` by pruning unreferenced leaf
   `RPCError` subclasses without custom capture/init logic and remapping their
   `rpc_errors_dict` entries to their immediate base error class (`BadRequestError`,
   `UnauthorizedError`, etc.), updating `telethon/errors/__init__.py` and
   `rpcbaseerrors.py` so base errors instantiate cleanly with the wire message.
3. Patch `telethon/client/downloads.py` and `telethon/client/uploads.py` to defer
   `import aiohttp` and `import PIL` until `_download_web_document` /
   `_resize_photo_if_needed` are actually called.
4. Defer typing-only references (`telethon/hints.py` via PEP 562 `__getattr__` and
   `from __future__ import annotations` in `tl/custom/message.py`, `client/messages.py`,
   `client/uploads.py`) and move unreferenced cold `telethon/tl/types/**` classes into
   lazy on-demand shard modules backed by PEP 562 `__getattr__`/`__dir__` and a lazy
   `alltlobjects.tlobjects` dict (zero classes deleted; 100% wire-deserialization safe).
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Sequence

_BASE_RPC_ERRORS = frozenset({
    "RPCError",
    "AuthKeyError",
    "BadRequestError",
    "FloodError",
    "ForbiddenError",
    "InvalidDCError",
    "NotFoundError",
    "ServerError",
    "TimedOutError",
    "UnauthorizedError",
})


def _collect_identifiers(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.alias):
            names.add(node.name)
            if node.asname:
                names.add(node.asname)
    return names


def _remove_line_ranges(src: str, ranges: list[tuple[int, int]]) -> str:
    if not ranges:
        return src
    lines = src.splitlines(keepends=True)
    drop: set[int] = set()
    for start, end in ranges:
        for ln in range(start, end + 1):
            drop.add(ln)
    return "".join(line for idx, line in enumerate(lines, 1) if idx not in drop)


def _node_line_range(node: ast.AST) -> tuple[int, int]:
    start = node.lineno
    if isinstance(node, ast.ClassDef) and node.decorator_list:
        start = min(start, *(d.lineno for d in node.decorator_list))
    end = node.end_lineno if node.end_lineno is not None else node.lineno
    return start, end


def _extract_node_source(src: str, node: ast.AST) -> str:
    lines = src.splitlines(keepends=True)
    start, end = _node_line_range(node)
    return "".join(lines[start - 1 : end])


def _is_tl_request_class(node: ast.ClassDef) -> bool:
    if not node.name.endswith("Request"):
        return False
    for base in node.bases:
        if isinstance(base, ast.Name) and base.id == "TLRequest":
            return True
        if isinstance(base, ast.Attribute) and base.attr == "TLRequest":
            return True
    return False


def _prune_functions(telethon_dir: Path, app_dirs: Sequence[Path]) -> dict[str, int]:
    funcs_dir = telethon_dir / "tl" / "functions"
    alltl_path = telethon_dir / "tl" / "alltlobjects.py"
    if not funcs_dir.is_dir():
        return {"requests_total": 0, "requests_kept": 0, "requests_pruned": 0, "alltlobjects_pruned": 0}

    # 1. Collect all referenced identifiers across app_dirs and telethon_dir (excluding tl/functions & alltlobjects).
    referenced: set[str] = set()
    scan_files: list[Path] = []
    for app_dir in app_dirs:
        if app_dir.is_dir():
            scan_files.extend(sorted(app_dir.rglob("*.py")))
        elif app_dir.is_file() and app_dir.suffix == ".py":
            scan_files.append(app_dir)

    for p in sorted(telethon_dir.rglob("*.py")):
        rel = p.relative_to(telethon_dir)
        if rel.parts[:2] == ("tl", "functions") or rel == Path("tl") / "alltlobjects.py":
            continue
        scan_files.append(p)

    for p in scan_files:
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        referenced.update(_collect_identifiers(tree))

    # 2. Parse all tl/functions/**.py files and locate TLRequest class definitions.
    func_files: list[tuple[Path, str, str, ast.Module, list[ast.ClassDef]]] = []
    all_req_classes: dict[tuple[str, str], ast.ClassDef] = {}
    name_to_keys: dict[str, list[tuple[str, str]]] = {}

    for p in sorted(funcs_dir.rglob("*.py")):
        src = p.read_text(encoding="utf-8")
        tree = ast.parse(src)
        rel = p.relative_to(funcs_dir)
        submod = "" if rel.name == "__init__.py" else ".".join(rel.with_suffix("").parts)
        req_nodes = [n for n in tree.body if isinstance(n, ast.ClassDef) and _is_tl_request_class(n)]
        func_files.append((p, submod, src, tree, req_nodes))
        for cls in req_nodes:
            key = (submod, cls.name)
            all_req_classes[key] = cls
            name_to_keys.setdefault(cls.name, []).append(key)

    # 3. Transitive closure over kept TLRequest classes.
    kept_keys: set[tuple[str, str]] = set()
    queue: list[tuple[str, str]] = []
    for name in referenced:
        for key in name_to_keys.get(name, ()):
            if key not in kept_keys:
                kept_keys.add(key)
                queue.append(key)

    while queue:
        cur = queue.pop()
        cls_node = all_req_classes[cur]
        for ident in _collect_identifiers(cls_node):
            for dep_key in name_to_keys.get(ident, ()):
                if dep_key not in kept_keys:
                    kept_keys.add(dep_key)
                    queue.append(dep_key)

    # 4. Rewrite tl/functions/**.py removing unreferenced TLRequest classes.
    pruned_keys: set[tuple[str, str]] = set()
    for p, submod, src, _tree, req_nodes in func_files:
        drop_ranges: list[tuple[int, int]] = []
        for cls in req_nodes:
            key = (submod, cls.name)
            if key not in kept_keys:
                pruned_keys.add(key)
                drop_ranges.append(_node_line_range(cls))
        if drop_ranges:
            new_src = _remove_line_ranges(src, drop_ranges)
            ast.parse(new_src)  # sanity check valid syntax
            p.write_text(new_src, encoding="utf-8")

    # 5. Rewrite tl/alltlobjects.py removing pruned functions.* entries while keeping 100% of types.*.
    alltl_pruned = 0
    if alltl_path.is_file() and pruned_keys:
        alltl_src = alltl_path.read_text(encoding="utf-8")
        alltl_tree = ast.parse(alltl_src)
        for node in alltl_tree.body:
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "tlobjects"
                and isinstance(node.value, ast.Dict)
            ):
                kept_entries: list[str] = []
                for k_node, v_node in zip(node.value.keys, node.value.values, strict=True):
                    if k_node is None:
                        continue
                    v_expr = ast.unparse(v_node)
                    drop_entry = False
                    if v_expr.startswith("functions."):
                        parts = v_expr.split(".")
                        if len(parts) == 2:
                            key = ("", parts[1])
                        else:
                            key = (".".join(parts[1:-1]), parts[-1])
                        if key in pruned_keys:
                            drop_entry = True
                            alltl_pruned += 1
                    if not drop_entry:
                        k_seg = ast.get_source_segment(alltl_src, k_node) or ast.unparse(k_node)
                        v_seg = ast.get_source_segment(alltl_src, v_node) or v_expr
                        kept_entries.append(f"    {k_seg}: {v_seg},\n")
                if alltl_pruned > 0:
                    lines = alltl_src.splitlines(keepends=True)
                    start_idx = node.lineno - 1
                    end_idx = node.end_lineno if node.end_lineno is not None else node.lineno
                    replacement = ["tlobjects = {\n", *kept_entries, "}\n"]
                    new_alltl = "".join(lines[:start_idx] + replacement + lines[end_idx:])
                    ast.parse(new_alltl)
                    alltl_path.write_text(new_alltl, encoding="utf-8")
                break

    total = len(all_req_classes)
    kept = len(kept_keys)
    return {
        "requests_total": total,
        "requests_kept": kept,
        "requests_pruned": len(pruned_keys),
        "alltlobjects_pruned": alltl_pruned,
    }


def _is_simple_leaf_rpc_error(node: ast.ClassDef) -> str | None:
    """Return immediate base name if `node` is a boilerplate leaf RPCError with no custom state."""
    if len(node.bases) != 1 or not isinstance(node.bases[0], ast.Name):
        return None
    base_name = node.bases[0].id
    if base_name not in _BASE_RPC_ERRORS:
        return None
    for item in node.body:
        if isinstance(item, ast.Expr) and isinstance(item.value, ast.Constant):
            continue
        if isinstance(item, ast.Pass):
            continue
        if isinstance(item, ast.FunctionDef):
            if item.name == "__reduce__":
                continue
            if item.name == "__init__":
                arg_names = [a.arg for a in item.args.args]
                if arg_names != ["self", "request"] or item.args.kwonlyargs or item.args.vararg or item.args.kwarg:
                    return None
                continue
            return None
        return None
    return base_name


def _compact_rpc_errors(telethon_dir: Path, app_dirs: Sequence[Path]) -> dict[str, int]:
    err_dir = telethon_dir / "errors"
    rpc_list_path = err_dir / "rpcerrorlist.py"
    if not rpc_list_path.is_file():
        return {"errors_total": 0, "errors_kept": 0, "errors_pruned": 0}

    rpc_src = rpc_list_path.read_text(encoding="utf-8")
    rpc_tree = ast.parse(rpc_src)

    # Collect all referenced identifiers across app_dirs and telethon_dir (excluding rpcerrorlist.py).
    referenced: set[str] = set()
    scan_files: list[Path] = []
    for app_dir in app_dirs:
        if app_dir.is_dir():
            scan_files.extend(sorted(app_dir.rglob("*.py")))
        elif app_dir.is_file() and app_dir.suffix == ".py":
            scan_files.append(app_dir)
    for p in sorted(telethon_dir.rglob("*.py")):
        if p == rpc_list_path:
            continue
        scan_files.append(p)
    for p in scan_files:
        try:
            referenced.update(_collect_identifiers(ast.parse(p.read_text(encoding="utf-8"))))
        except SyntaxError:
            continue

    # Collect class names subclassed within rpcerrorlist.py or referenced in rpc_errors_re.
    subclassed: set[str] = set()
    regex_classes: set[str] = set()
    class_nodes: list[ast.ClassDef] = []
    dict_assign: ast.Assign | None = None

    for node in rpc_tree.body:
        if isinstance(node, ast.ClassDef):
            class_nodes.append(node)
            for b in node.bases:
                if isinstance(b, ast.Name):
                    subclassed.add(b.id)
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            tname = node.targets[0].id
            if tname == "rpc_errors_re":
                regex_classes.update(_collect_identifiers(node.value))
            elif tname == "rpc_errors_dict":
                dict_assign = node

    pruned_to_base: dict[str, str] = {}
    drop_ranges: list[tuple[int, int]] = []
    for cls in class_nodes:
        base_name = _is_simple_leaf_rpc_error(cls)
        if (
            base_name is not None
            and cls.name not in referenced
            and cls.name not in subclassed
            and cls.name not in regex_classes
        ):
            pruned_to_base[cls.name] = base_name
            drop_ranges.append(_node_line_range(cls))

    if drop_ranges and dict_assign is not None and isinstance(dict_assign.value, ast.Dict):
        # Rewrite rpc_errors_dict values pointing to pruned classes -> their immediate base error class.
        dict_lines = ["rpc_errors_dict = {\n"]
        for k_node, v_node in zip(dict_assign.value.keys, dict_assign.value.values, strict=True):
            if k_node is None:
                continue
            k_seg = ast.get_source_segment(rpc_src, k_node) or ast.unparse(k_node)
            v_name = v_node.id if isinstance(v_node, ast.Name) else ast.unparse(v_node)
            v_out = pruned_to_base.get(v_name, v_name)
            dict_lines.append(f"    {k_seg}: {v_out},\n")
        dict_lines.append("}\n")

        lines = rpc_src.splitlines(keepends=True)
        d_start = dict_assign.lineno - 1
        d_end = dict_assign.end_lineno if dict_assign.end_lineno is not None else dict_assign.lineno
        drop_set: set[int] = set()
        for s, e in drop_ranges:
            for ln in range(s, e + 1):
                drop_set.add(ln)

        out_lines: list[str] = []
        for idx, line in enumerate(lines, 1):
            if idx - 1 == d_start:
                out_lines.extend(dict_lines)
                continue
            if d_start < idx - 1 < d_end:
                continue
            if idx in drop_set:
                continue
            out_lines.append(line)

        new_rpc = "".join(out_lines)
        ast.parse(new_rpc)
        rpc_list_path.write_text(new_rpc, encoding="utf-8")

        # Ensure rpc_message_to_error and RPCError.__init__ handle base classes in rpc_errors_dict cleanly.
        err_init = err_dir / "__init__.py"
        if err_init.is_file():
            init_src = err_init.read_text(encoding="utf-8")
            old_snippet = (
                "    cls = rpc_errors_dict.get(rpc_error.error_message.upper(), None)\n"
                "    if cls:\n"
                "        return cls(request=request)\n"
            )
            new_snippet = (
                "    cls = rpc_errors_dict.get(rpc_error.error_message.upper(), None)\n"
                "    if cls:\n"
                "        if cls in base_errors.values():\n"
                "            return cls(request=request, message=rpc_error.error_message, code=rpc_error.error_code)\n"
                "        return cls(request=request)\n"
            )
            if old_snippet in init_src:
                init_src = init_src.replace(old_snippet, new_snippet, 1)
                ast.parse(init_src)
                err_init.write_text(init_src, encoding="utf-8")

        rpc_base = err_dir / "rpcbaseerrors.py"
        if rpc_base.is_file():
            base_src = rpc_base.read_text(encoding="utf-8")
            old_sig = "    def __init__(self, request, message, code=None):\n"
            new_sig = (
                "    def __init__(self, request, message=None, code=None):\n"
                "        if message is None:\n"
                "            message = self.message\n"
            )
            if old_sig in base_src:
                base_src = base_src.replace(old_sig, new_sig, 1)
                ast.parse(base_src)
                rpc_base.write_text(base_src, encoding="utf-8")

    total = len(class_nodes)
    pruned = len(drop_ranges)
    return {"errors_total": total, "errors_kept": total - pruned, "errors_pruned": pruned}


def _patch_downloads_and_uploads(telethon_dir: Path) -> dict[str, int]:
    downloads_patched = 0
    uploads_patched = 0

    dl_path = telethon_dir / "client" / "downloads.py"
    if dl_path.is_file():
        src = dl_path.read_text(encoding="utf-8")
        old_imp = "try:\n    import aiohttp\nexcept ImportError:\n    aiohttp = None\n"
        old_use = "        if not aiohttp:\n"
        new_use = (
            "        global aiohttp\n"
            "        if aiohttp is None:\n"
            "            try:\n"
            "                import aiohttp as _aiohttp\n"
            "                aiohttp = _aiohttp\n"
            "            except ImportError:\n"
            "                aiohttp = False\n"
            "        if not aiohttp:\n"
        )
        if old_imp in src and old_use in src:
            new_src = src.replace(old_imp, "aiohttp = None\n", 1).replace(old_use, new_use, 1)
            ast.parse(new_src)
            dl_path.write_text(new_src, encoding="utf-8")
            downloads_patched = 1

    ul_path = telethon_dir / "client" / "uploads.py"
    if ul_path.is_file():
        src = ul_path.read_text(encoding="utf-8")
        old_imp = "try:\n    import PIL\n    import PIL.Image\nexcept ImportError:\n    PIL = None\n"
        old_check = (
            "    if (not is_image\n"
            "            or PIL is None\n"
            "            or (isinstance(file, io.IOBase) and not file.seekable())):\n"
        )
        new_check = (
            "    global PIL\n"
            "    if is_image and PIL is None:\n"
            "        try:\n"
            "            import PIL as _PIL\n"
            "            import PIL.Image\n"
            "            if getattr(_PIL.Image, '_initialized', 0) < 2 and isinstance(getattr(_PIL.Image, '_plugins', None), list):\n"
            "                _PIL.Image._plugins[:] = [p for p in _PIL.Image._plugins if p in {'BmpImagePlugin','GifImagePlugin','IcoImagePlugin','JpegImagePlugin','PngImagePlugin','PpmImagePlugin','TiffImagePlugin','WebPImagePlugin'}]\n"
            "            PIL = _PIL\n"
            "        except ImportError:\n"
            "            PIL = False\n"
            "    if (not is_image\n"
            "            or not PIL\n"
            "            or (isinstance(file, io.IOBase) and not file.seekable())):\n"
        )
        if old_imp in src and old_check in src:
            new_src = src.replace(old_imp, "PIL = None\n", 1).replace(old_check, new_check, 1)
            ast.parse(new_src)
            ul_path.write_text(new_src, encoding="utf-8")
            uploads_patched = 1

    return {"downloads_patched": downloads_patched, "uploads_patched": uploads_patched}


def _patch_lazy_hints(telethon_dir: Path) -> int:
    """Defer typing-only Union aliases in `telethon/hints.py` until accessed via PEP 562 `__getattr__`."""
    hints_path = telethon_dir / "hints.py"
    if not hints_path.is_file():
        return 0
    src = hints_path.read_text(encoding="utf-8")
    if "def _load_hints(" in src:
        return 0
    body_lines: list[str] = []
    for line in src.splitlines():
        stripped = line.strip()
        if stripped in ("from . import helpers", "TotalList = helpers.TotalList"):
            continue
        body_lines.append(f"    {line}" if line else "")
    new_src = (
        "from . import helpers\n"
        "\n"
        "TotalList = helpers.TotalList\n"
        "_LOADED = False\n"
        "\n"
        "\n"
        "def _load_hints():\n"
        "    global _LOADED\n"
        "    if _LOADED:\n"
        "        return\n"
        "    _LOADED = True\n"
        + "\n".join(body_lines)
        + "\n"
        "    globals().update({k: v for k, v in locals().items() if not k.startswith('_')})\n"
        "\n"
        "\n"
        "def __getattr__(name):\n"
        "    if not _LOADED:\n"
        "        _load_hints()\n"
        "        if name in globals():\n"
        "            return globals()[name]\n"
        "    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')\n"
    )
    ast.parse(new_src)
    hints_path.write_text(new_src, encoding="utf-8")
    return 1


def _patch_deferred_annotations(telethon_dir: Path) -> int:
    """Add `from __future__ import annotations` to Telethon modules whose signatures touch `types.Type*`."""
    targets = (
        telethon_dir / "tl" / "custom" / "message.py",
        telethon_dir / "client" / "messages.py",
        telethon_dir / "client" / "uploads.py",
        telethon_dir / "extensions" / "html.py",
    )
    patched = 0
    for path in targets:
        if not path.is_file():
            continue
        src = path.read_text(encoding="utf-8")
        if "from __future__ import annotations" in src:
            continue
        if path.name == "html.py" and path.parent.name == "extensions":
            src = src.replace("MessageEntityCustomEmoji, TypeMessageEntity", "MessageEntityCustomEmoji", 1)
        tree = ast.parse(src)
        insert_after = 0
        if (
            tree.body
            and isinstance(tree.body[0], ast.Expr)
            and isinstance(tree.body[0].value, ast.Constant)
            and isinstance(tree.body[0].value.value, str)
        ):
            insert_after = tree.body[0].end_lineno or tree.body[0].lineno
        lines = src.splitlines(keepends=True)
        new_src = "".join(
            lines[:insert_after] + ["from __future__ import annotations\n"] + lines[insert_after:]
        )
        ast.parse(new_src)
        path.write_text(new_src, encoding="utf-8")
        patched += 1
    return patched


def _parse_type_alias(node: ast.AST) -> tuple[str, list[str]] | None:
    """Match generated `TypeFoo = Bar` or `TypeFoo = Union[Bar, Baz]` aliases in `tl/types/*.py`."""
    if not (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)):
        return None
    name = node.targets[0].id
    if not name.startswith("Type"):
        return None
    val = node.value
    if isinstance(val, ast.Name):
        return name, [val.id]
    if isinstance(val, ast.Subscript) and isinstance(val.value, ast.Name) and val.value.id == "Union":
        sl = val.slice
        if isinstance(sl, ast.Tuple) and all(isinstance(el, ast.Name) for el in sl.elts):
            return name, [el.id for el in sl.elts]
        if isinstance(sl, ast.Name):
            return name, [sl.id]
    return None


def _lazy_shard_types(telethon_dir: Path, app_dirs: Sequence[Path], *, shard_size: int = 32) -> dict[str, int]:
    """Move unreferenced cold `telethon/tl/types/**` classes into lazy on-demand shard modules."""
    types_dir = telethon_dir / "tl" / "types"
    alltl_path = telethon_dir / "tl" / "alltlobjects.py"
    if not types_dir.is_dir() or not alltl_path.is_file():
        return {"types_total": 0, "types_eager": 0, "types_lazy": 0, "types_shards": 0}
    if (types_dir / "_lazy").exists():
        return {"types_total": 0, "types_eager": 0, "types_lazy": 0, "types_shards": 0}

    # 1. Collect referenced identifiers across app_dirs and telethon (excluding tl/types, alltlobjects, hints).
    referenced: set[str] = set()
    scan_files: list[Path] = []
    for app_dir in app_dirs:
        if app_dir.is_dir():
            scan_files.extend(sorted(app_dir.rglob("*.py")))
        elif app_dir.is_file() and app_dir.suffix == ".py":
            scan_files.append(app_dir)

    for p in sorted(telethon_dir.rglob("*.py")):
        rel = p.relative_to(telethon_dir)
        if rel.parts[:2] == ("tl", "types") or rel in (Path("tl") / "alltlobjects.py", Path("hints.py")):
            continue
        scan_files.append(p)

    for p in scan_files:
        try:
            referenced.update(_collect_identifiers(ast.parse(p.read_text(encoding="utf-8"))))
        except SyntaxError:
            continue

    # 2. Parse all tl/types/**.py files and catalog ClassDef & Type* alias definitions.
    type_files: list[tuple[Path, str, str, ast.Module, list[ast.ClassDef], list[tuple[ast.Assign, str, list[str]]]]] = []
    all_classes: dict[tuple[str, str], ast.ClassDef] = {}
    name_to_keys: dict[str, list[tuple[str, str]]] = {}

    for p in sorted(types_dir.rglob("*.py")):
        src = p.read_text(encoding="utf-8")
        tree = ast.parse(src)
        rel = p.relative_to(types_dir)
        submod = "" if rel.name == "__init__.py" else ".".join(rel.with_suffix("").parts)
        cls_nodes: list[ast.ClassDef] = []
        alias_nodes: list[tuple[ast.Assign, str, list[str]]] = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                cls_nodes.append(node)
                key = (submod, node.name)
                all_classes[key] = node
                name_to_keys.setdefault(node.name, []).append(key)
            else:
                parsed = _parse_type_alias(node)
                if parsed is not None:
                    alias_nodes.append((node, parsed[0], parsed[1]))
        type_files.append((p, submod, src, tree, cls_nodes, alias_nodes))

    # 3. Transitive closure over eager classes (plus any class referencing a sibling class at runtime, e.g. FutureSalts).
    eager_keys: set[tuple[str, str]] = set()
    queue: list[tuple[str, str]] = []
    for name in referenced:
        for key in name_to_keys.get(name, ()):
            if key not in eager_keys:
                eager_keys.add(key)
                queue.append(key)

    while queue:
        cur = queue.pop()
        cls_node = all_classes[cur]
        for ident in _collect_identifiers(cls_node):
            for dep_key in name_to_keys.get(ident, ()):
                if dep_key not in eager_keys:
                    eager_keys.add(dep_key)
                    queue.append(dep_key)

    for key, cls_node in all_classes.items():
        if key in eager_keys:
            continue
        submod = key[0]
        for item in cls_node.body:
            if isinstance(item, ast.FunctionDef):
                for inner in ast.walk(item):
                    if isinstance(inner, ast.Name) and (submod, inner.id) in all_classes and inner.id != key[1]:
                        eager_keys.add(key)
                        eager_keys.add((submod, inner.id))

    submods_with_eager = {submod for submod, _ in eager_keys if submod}

    # 4. Write cold classes into compact shard modules under tl/types/_lazy/.
    lazy_dir = types_dir / "_lazy"
    lazy_dir.mkdir(exist_ok=True)
    (lazy_dir / "__init__.py").write_text("", encoding="utf-8")

    shard_header = (
        "from ...tlobject import TLObject\n"
        "from typing import Optional, List, Union, TYPE_CHECKING\n"
        "import os, struct\n"
        "from datetime import datetime\n\n"
    )

    cold_map: dict[tuple[str, str], str] = {}
    shard_idx = 0

    for p, submod, src, tree, cls_nodes, alias_nodes in type_files:
        cold_nodes = [c for c in cls_nodes if (submod, c.name) not in eager_keys]
        canonical_mod = "telethon.tl.types" if not submod else f"telethon.tl.types.{submod}"

        mod_lazy_entries: list[str] = []
        for i in range(0, len(cold_nodes), shard_size):
            batch = cold_nodes[i : i + shard_size]
            shard_name = f"s{shard_idx}"
            shard_idx += 1
            body_parts = [shard_header]
            cls_names: list[str] = []
            for cls in batch:
                body_parts.append(_extract_node_source(src, cls))
                body_parts.append("\n\n")
                cold_map[(submod, cls.name)] = shard_name
                mod_lazy_entries.append(f"    {cls.name!r}: {shard_name!r},\n")
                cls_names.append(cls.name)
            body_parts.append(
                f"for _cls in ({', '.join(cls_names)},):\n"
                f"    _cls.__module__ = {canonical_mod!r}\n"
            )
            shard_src = "".join(body_parts)
            ast.parse(shard_src)
            (lazy_dir / f"{shard_name}.py").write_text(shard_src, encoding="utf-8")

        drop_ranges = [_node_line_range(c) for c in cold_nodes]
        lazy_alias_entries: list[str] = []
        for anode, aname, members in alias_nodes:
            if any((submod, m) not in eager_keys for m in members):
                drop_ranges.append(_node_line_range(anode))
                lazy_alias_entries.append(f"    {aname!r}: {tuple(members)!r},\n")

        lazy_submods: list[str] = []
        eager_submod_replacement: tuple[int, int, str] | None = None
        if submod == "":
            for node in tree.body:
                if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module is None:
                    imported = [a.name for a in node.names]
                    eager_sub = [n for n in imported if n in submods_with_eager]
                    lazy_submods = [n for n in imported if n not in submods_with_eager]
                    if lazy_submods:
                        s_ln, e_ln = _node_line_range(node)
                        rep = f"from . import {', '.join(eager_sub)}\n" if eager_sub else ""
                        eager_submod_replacement = (s_ln, e_ln, rep)
                    break

        if not drop_ranges and not lazy_submods:
            continue

        lines = src.splitlines(keepends=True)
        drop_set: set[int] = set()
        for s_ln, e_ln in drop_ranges:
            for ln in range(s_ln, e_ln + 1):
                drop_set.add(ln)

        out_lines: list[str] = []
        for idx, line in enumerate(lines, 1):
            if eager_submod_replacement is not None:
                rs, re_ln, rep = eager_submod_replacement
                if idx == rs:
                    if rep:
                        out_lines.append(rep)
                    continue
                if rs < idx <= re_ln:
                    continue
            if idx in drop_set:
                continue
            out_lines.append(line)

        new_src = "".join(out_lines)
        lazy_hook_parts = [
            "\nimport importlib as _importlib\n",
            "import sys as _sys\n",
            "_LAZY_CLASSES = {\n",
            *mod_lazy_entries,
            "}\n",
            "_LAZY_ALIASES = {\n",
            *lazy_alias_entries,
            "}\n",
            f"_LAZY_SUBMODULES = frozenset({tuple(lazy_submods)!r})\n",
            "def __getattr__(name):\n",
            "    shard = _LAZY_CLASSES.get(name)\n",
            "    if shard is not None:\n",
            "        mod = _importlib.import_module(f'telethon.tl.types._lazy.{shard}')\n",
            "        val = getattr(mod, name)\n",
            "        globals()[name] = val\n",
            "        return val\n",
            "    if name in _LAZY_SUBMODULES:\n",
            "        mod = _importlib.import_module(f'telethon.tl.types.{name}')\n",
            "        globals()[name] = mod\n",
            "        return mod\n",
            "    members = _LAZY_ALIASES.get(name)\n",
            "    if members is not None:\n",
            "        me = _sys.modules[__name__]\n",
            "        resolved = tuple(getattr(me, m) for m in members)\n",
            "        val = resolved[0] if len(resolved) == 1 else Union[resolved]\n",
            "        globals()[name] = val\n",
            "        return val\n",
            "    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')\n",
            "def __dir__():\n",
            "    return sorted(set(globals()) | set(_LAZY_CLASSES) | set(_LAZY_ALIASES) | set(_LAZY_SUBMODULES))\n",
        ]
        new_src = new_src + "".join(lazy_hook_parts)
        ast.parse(new_src)
        p.write_text(new_src, encoding="utf-8")

    # 5. Rewrite tl/alltlobjects.py so cold types resolve lazily by constructor_id on demand.
    alltl_src = alltl_path.read_text(encoding="utf-8")
    alltl_tree = ast.parse(alltl_src)
    for node in alltl_tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "tlobjects"
            and isinstance(node.value, ast.Dict)
        ):
            eager_entries: list[str] = []
            lazy_entries: list[str] = []
            for k_node, v_node in zip(node.value.keys, node.value.values, strict=True):
                if k_node is None:
                    continue
                k_seg = ast.get_source_segment(alltl_src, k_node) or ast.unparse(k_node)
                v_expr = ast.unparse(v_node)
                if v_expr.startswith("types."):
                    parts = v_expr.split(".")
                    key = ("", parts[1]) if len(parts) == 2 else (".".join(parts[1:-1]), parts[-1])
                    shard = cold_map.get(key)
                    if shard is not None:
                        lazy_entries.append(f"    {k_seg}: ({shard!r}, {key[1]!r}, {key[0]!r}),\n")
                        continue
                v_seg = ast.get_source_segment(alltl_src, v_node) or v_expr
                eager_entries.append(f"    {k_seg}: {v_seg},\n")

            lines = alltl_src.splitlines(keepends=True)
            s_idx = node.lineno - 1
            e_idx = node.end_lineno if node.end_lineno is not None else node.lineno
            replacement = [
                "import importlib as _importlib\n",
                "import sys as _sys\n",
                "_LAZY_TLOBJECTS = {\n",
                *lazy_entries,
                "}\n",
                "class _LazyTLObjects(dict):\n",
                "    def _load(self, key):\n",
                "        spec = _LAZY_TLOBJECTS.get(key)\n",
                "        if spec is None:\n",
                "            return None\n",
                "        shard, name, submod = spec\n",
                "        mod = _importlib.import_module(f'telethon.tl.types._lazy.{shard}')\n",
                "        cls = getattr(mod, name)\n",
                "        dict.__setitem__(self, key, cls)\n",
                "        if not submod:\n",
                "            setattr(types, name, cls)\n",
                "        elif (tmod := _sys.modules.get(f'telethon.tl.types.{submod}')) is not None:\n",
                "            setattr(tmod, name, cls)\n",
                "        return cls\n",
                "    def get(self, key, default=None):\n",
                "        val = dict.get(self, key)\n",
                "        if val is not None:\n",
                "            return val\n",
                "        loaded = self._load(key)\n",
                "        return default if loaded is None else loaded\n",
                "    def __getitem__(self, key):\n",
                "        try:\n",
                "            return dict.__getitem__(self, key)\n",
                "        except KeyError:\n",
                "            loaded = self._load(key)\n",
                "            if loaded is None:\n",
                "                raise\n",
                "            return loaded\n",
                "    def __contains__(self, key):\n",
                "        return dict.__contains__(self, key) or key in _LAZY_TLOBJECTS\n",
                "tlobjects = _LazyTLObjects({\n",
                *eager_entries,
                "})\n",
            ]
            new_alltl = "".join(lines[:s_idx] + replacement + lines[e_idx:])
            ast.parse(new_alltl)
            alltl_path.write_text(new_alltl, encoding="utf-8")
            break

    return {
        "types_total": len(all_classes),
        "types_eager": len(eager_keys),
        "types_lazy": len(cold_map),
        "types_shards": shard_idx,
    }


def slim_telethon_tree(telethon_dir: Path, app_dirs: Sequence[Path]) -> dict[str, int]:
    """Tree-shake an installed `telethon` package directory in place for the given `app_dirs`."""
    telethon_dir = Path(telethon_dir)
    resolved_apps = [Path(d) for d in app_dirs]
    stats: dict[str, int] = {}
    stats.update(_prune_functions(telethon_dir, resolved_apps))
    stats.update(_compact_rpc_errors(telethon_dir, resolved_apps))
    stats.update(_patch_downloads_and_uploads(telethon_dir))
    stats["hints_patched"] = _patch_lazy_hints(telethon_dir)
    stats["annotations_patched"] = _patch_deferred_annotations(telethon_dir)
    stats.update(_lazy_shard_types(telethon_dir, resolved_apps))
    return stats


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2:
        print("Usage: python -m bridge._slim_telethon <telethon_dir> <app_dir> [<app_dir>...]", file=sys.stderr)
        return 2
    telethon_dir = Path(args[0])
    app_dirs = [Path(p) for p in args[1:]]
    stats = slim_telethon_tree(telethon_dir, app_dirs)
    print(
        "Slimmed telethon: "
        f"requests {stats['requests_kept']}/{stats['requests_total']} kept "
        f"({stats['requests_pruned']} pruned, {stats['alltlobjects_pruned']} alltlobjects dropped); "
        f"types {stats['types_eager']}/{stats['types_total']} eager "
        f"({stats['types_lazy']} lazy across {stats['types_shards']} shards); "
        f"rpc_errors {stats['errors_kept']}/{stats['errors_total']} kept "
        f"({stats['errors_pruned']} pruned); "
        f"downloads_patched={stats['downloads_patched']} uploads_patched={stats['uploads_patched']} "
        f"hints_patched={stats['hints_patched']} annotations_patched={stats['annotations_patched']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
