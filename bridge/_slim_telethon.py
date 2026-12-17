"""Build-time Telethon AST tree-shaker for Docker images.

Usage:
    python3 -m bridge._slim_telethon /opt/dist-packages/telethon /stage/app/bridge

Safe static optimizations applied at image build time:
1. Prune unreferenced `TLRequest` classes from `telethon/tl/functions/**.py` and
   drop their entries from `telethon/tl/alltlobjects.py` while keeping 100% of
   `telethon.tl.types.**` untouched (zero wire-deserialization risk).
2. Compact `telethon/errors/rpcerrorlist.py` by pruning unreferenced leaf
   `RPCError` subclasses without custom capture/init logic and remapping their
   `rpc_errors_dict` entries to their immediate base error class (`BadRequestError`,
   `UnauthorizedError`, etc.), updating `telethon/errors/__init__.py` and
   `rpcbaseerrors.py` so base errors instantiate cleanly with the wire message.
3. Patch `telethon/client/downloads.py` and `telethon/client/uploads.py` to defer
   `import aiohttp` and `import PIL` until `_download_web_document` /
   `_resize_photo_if_needed` are actually called.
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


def _node_line_range(node: ast.ClassDef) -> tuple[int, int]:
    start = node.lineno
    if node.decorator_list:
        start = min(start, *(d.lineno for d in node.decorator_list))
    end = node.end_lineno if node.end_lineno is not None else node.lineno
    return start, end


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


def slim_telethon_tree(telethon_dir: Path, app_dirs: Sequence[Path]) -> dict[str, int]:
    """Tree-shake an installed `telethon` package directory in place for the given `app_dirs`."""
    telethon_dir = Path(telethon_dir)
    resolved_apps = [Path(d) for d in app_dirs]
    stats: dict[str, int] = {}
    stats.update(_prune_functions(telethon_dir, resolved_apps))
    stats.update(_compact_rpc_errors(telethon_dir, resolved_apps))
    stats.update(_patch_downloads_and_uploads(telethon_dir))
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
        f"rpc_errors {stats['errors_kept']}/{stats['errors_total']} kept "
        f"({stats['errors_pruned']} pruned); "
        f"downloads_patched={stats['downloads_patched']} uploads_patched={stats['uploads_patched']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
