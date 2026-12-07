import ast
from default.base import BaseRule, FileContext


class AsyncHygieneRule(BaseRule):
    BLOCKING_NETWORK_ATTRS = {
        ("requests", "get"),
        ("requests", "post"),
        ("requests", "put"),
        ("requests", "delete"),
        ("requests", "patch"),
        ("requests", "head"),
        ("requests", "request"),
        ("requests", "Session"),
        ("httpx", "get"),
        ("httpx", "post"),
        ("httpx", "put"),
        ("httpx", "delete"),
        ("httpx", "patch"),
        ("httpx", "head"),
        ("httpx", "Client"),
        ("urllib", "urlopen"),
    }

    BLOCKING_SUBPROCESS_ATTRS = {
        ("subprocess", "run"),
        ("subprocess", "Popen"),
        ("subprocess", "call"),
        ("subprocess", "check_call"),
        ("subprocess", "check_output"),
        ("os", "system"),
        ("os", "popen"),
    }

    BLOCKING_SHUTIL_ATTRS = {
        ("shutil", "copy"),
        ("shutil", "copy2"),
        ("shutil", "copytree"),
        ("shutil", "rmtree"),
        ("shutil", "move"),
        ("shutil", "disk_usage"),
    }

    BLOCKING_SMTP_ATTRS = {
        ("smtplib", "SMTP"),
        ("smtplib", "SMTP_SSL"),
    }

    CONFIG_FS_FUNCS = {
        "read_text",
        "write_text",
        "read_bytes",
        "write_bytes",
        "read_json",
        "write_json",
        "read_yaml",
        "write_yaml",
        "list_files",
        "ensure_dir",
        "sys_read_bytes",
        "sys_read_text",
        "sys_write_text",
        "open",
    }

    LIFECYCLE_EXEMPT_NAMES = {
        "start",
        "stop",
        "close",
        "shutdown",
        "__aenter__",
        "__aexit__",
        "__aiter__",
        "__anext__",
    }

    ROUTE_DECORATOR_ATTRS = {"get", "post", "put", "delete", "patch", "head", "options", "api_route", "websocket"}
    EXEMPT_DECORATORS = {"abstractmethod", "override", "asynccontextmanager", "exception_handler"}

    def __init__(self, context: FileContext):
        super().__init__(context)
        self._config_delete_imported = False
        self._sync_io_helpers: dict[str, set[str]] = {}

    def run(self, tree: ast.AST) -> tuple[list[str], list[str]]:
        if self.ctx.is_test_file or self.ctx.is_config_file:
            return [], []
        self._index_module(tree)
        return super().run(tree)

    @staticmethod
    def _iter_direct_nodes(fn: ast.FunctionDef | ast.AsyncFunctionDef):
        stack = list(fn.body)
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            yield node
            stack.extend(ast.iter_child_nodes(node))

    @staticmethod
    def _call_parts(call: ast.Call) -> tuple[str | None, str | None]:
        func = call.func
        if isinstance(func, ast.Name):
            return None, func.id
        if isinstance(func, ast.Attribute):
            if isinstance(func.value, ast.Name):
                return func.value.id, func.attr
            if isinstance(func.value, ast.Attribute):
                return func.value.attr, func.attr
        return None, None

    def _is_fs_func_name(self, name: str) -> bool:
        if name == "delete":
            return self._config_delete_imported
        return name in self.CONFIG_FS_FUNCS

    def _index_module(self, tree: ast.AST) -> None:
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.module.endswith("config") or node.module.endswith("config.files"):
                    if any((a.asname or a.name) == "delete" for a in node.names):
                        self._config_delete_imported = True

        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            ops: set[str] = set()
            for child in self._iter_direct_nodes(node):
                if not isinstance(child, ast.Call):
                    continue
                base, attr = self._call_parts(child)
                if base is None and attr and self._is_fs_func_name(attr):
                    ops.add(attr)
                elif (base, attr) in self.BLOCKING_SHUTIL_ATTRS:
                    ops.add(f"{base}.{attr}")
            if ops:
                self._sync_io_helpers[node.name] = ops

    @staticmethod
    def _is_stub_body(body: list[ast.stmt]) -> bool:
        stmts = [
            s for s in body
            if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str))
        ]
        if not stmts:
            return True
        if len(stmts) == 1:
            only = stmts[0]
            if isinstance(only, ast.Pass):
                return True
            if isinstance(only, ast.Expr) and isinstance(only.value, ast.Constant) and only.value.value is Ellipsis:
                return True
            if isinstance(only, ast.Raise):
                return True
        return False

    def _decorator_names(self, node: ast.AsyncFunctionDef) -> set[str]:
        names: set[str] = set()
        for dec in node.decorator_list:
            target = dec.func if isinstance(dec, ast.Call) else dec
            if isinstance(target, ast.Name):
                names.add(target.id)
            elif isinstance(target, ast.Attribute):
                names.add(target.attr)
        return names

    @staticmethod
    def _is_nonblocking_flock(call: ast.Call) -> bool:
        for arg in call.args:
            for sub in ast.walk(arg):
                if isinstance(sub, ast.Attribute) and sub.attr in ("LOCK_NB", "LOCK_UN"):
                    return True
                if isinstance(sub, ast.Name) and sub.id in ("LOCK_NB", "LOCK_UN"):
                    return True
        return False

    @staticmethod
    def _collect_offloaded_call_ids(node: ast.AsyncFunctionDef) -> set[int]:
        offloaded: set[int] = set()
        for child in AsyncHygieneRule._iter_direct_nodes(node):
            if not isinstance(child, ast.Call):
                continue
            _, attr = AsyncHygieneRule._call_parts(child)
            if attr in ("to_thread", "run_in_executor"):
                for arg in child.args:
                    offloaded.add(id(arg))
        return offloaded

    def _check_blocking_calls(self, node: ast.AsyncFunctionDef) -> None:
        offloaded = self._collect_offloaded_call_ids(node)
        fs_hits: list[tuple[ast.Call, str]] = []

        for child in self._iter_direct_nodes(node):
            if not isinstance(child, ast.Call) or id(child) in offloaded:
                continue
            base, attr = self._call_parts(child)
            pair = (base, attr)

            if pair == ("time", "sleep"):
                self.add_violation(
                    child,
                    f"❌ [Async Blocking] Blocking 'time.sleep()' inside 'async def {node.name}()' freezes the event loop.",
                    suggestion="Replace with 'await asyncio.sleep(...)' so concurrent requests keep flowing.",
                )
            elif pair in self.BLOCKING_NETWORK_ATTRS:
                self.add_violation(
                    child,
                    f"❌ [Async Blocking] Blocking network call '{base}.{attr}()' inside 'async def {node.name}()'.",
                    suggestion="Use 'async with httpx.AsyncClient() as client: await client....' instead.",
                )
            elif pair in self.BLOCKING_SUBPROCESS_ATTRS:
                self.add_violation(
                    child,
                    f"❌ [Async Blocking] Blocking process call '{base}.{attr}()' inside 'async def {node.name}()'.",
                    suggestion="Use 'await asyncio.create_subprocess_exec(...)' or offload via 'await asyncio.to_thread(subprocess.run, ...)'.",
                )
            elif pair in self.BLOCKING_SMTP_ATTRS:
                self.add_violation(
                    child,
                    f"❌ [Async Blocking] Blocking SMTP call '{base}.{attr}()' inside 'async def {node.name}()'.",
                    suggestion="Offload via 'await asyncio.to_thread(...)' or use an async SMTP client.",
                )
            elif pair in self.BLOCKING_SHUTIL_ATTRS:
                self.add_violation(
                    child,
                    f"❌ [Async Blocking] Blocking filesystem op '{base}.{attr}()' inside 'async def {node.name}()'.",
                    suggestion=f"Offload via 'await asyncio.to_thread({base}.{attr}, ...)'.",
                )
            elif pair == ("fcntl", "flock") and not self._is_nonblocking_flock(child):
                self.add_violation(
                    child,
                    f"❌ [Async Blocking] Blocking 'fcntl.flock()' without 'LOCK_NB' inside 'async def {node.name}()'.",
                    suggestion="Pass 'fcntl.LOCK_EX | fcntl.LOCK_NB' with 'await asyncio.sleep(...)' backoff or offload via 'await asyncio.to_thread(...)'.",
                )
            elif base is None and attr and self._is_fs_func_name(attr):
                fs_hits.append((child, f"{attr}()"))
            elif base in (None, "self", "cls") and attr in self._sync_io_helpers:
                ops_str = ", ".join(sorted(self._sync_io_helpers[attr]))
                fs_hits.append((child, f"{attr}() [disk I/O: {ops_str}]"))

        if len(fs_hits) == 1:
            call_node, label = fs_hits[0]
            self.add_violation(
                call_node,
                f"⚠️ [Async Disk I/O] Blocking filesystem call '{label}' inside 'async def {node.name}()'.",
                suggestion="Offload to worker thread via 'await asyncio.to_thread(...)' so the event loop does not stall.",
            )
        elif len(fs_hits) > 1:
            first_node = min(fs_hits, key=lambda pair: pair[0].lineno)[0]
            unique_labels = list(dict.fromkeys(lbl for _, lbl in fs_hits))
            if len(unique_labels) == 1:
                self.add_violation(
                    first_node,
                    f"⚠️ [Async Disk I/O] Blocking filesystem call '{unique_labels[0]}' invoked {len(fs_hits)}x inside 'async def {node.name}()'.",
                    suggestion="Offload each call via 'await asyncio.to_thread(...)' (or consolidate into a single offloaded sync helper) so the event loop does not stall.",
                )
            else:
                labels = ", ".join(unique_labels)
                clean_name = node.name.lstrip("_") or "op"
                self.add_violation(
                    first_node,
                    f"⚠️ [Async Disk I/O] Multiple blocking disk I/O calls ({labels}) inside 'async def {node.name}()'.",
                    suggestion=f"Group these file operations into a single sync helper 'def _{clean_name}_io_sync(...)' and invoke it once via 'await asyncio.to_thread(...)' to avoid repeated thread-hop overhead.",
                )

    def _check_unnecessary_async(self, node: ast.AsyncFunctionDef) -> None:
        if node.name in self.LIFECYCLE_EXEMPT_NAMES:
            return
        if node.name.endswith("_handler"):
            return
        if self._is_stub_body(node.body):
            return
        dec_names = self._decorator_names(node)
        if dec_names & self.EXEMPT_DECORATORS:
            return

        has_async_op = any(
            isinstance(child, (ast.Await, ast.AsyncWith, ast.AsyncFor, ast.Yield, ast.YieldFrom))
            for child in self._iter_direct_nodes(node)
        )
        if has_async_op:
            return

        if dec_names & self.ROUTE_DECORATOR_ATTRS:
            suggestion = f"Convert route '{node.name}()' to regular 'def' (no awaitable I/O found; FastAPI handles sync routes cleanly)."
        else:
            suggestion = f"Convert 'async def {node.name}()' to regular 'def' — no awaitable I/O found, avoids coroutine overhead and caller async contamination."
        self.add_violation(
            node,
            f"⚠️ [Unnecessary Async] 'async def {node.name}()' contains no 'await', 'async with', or 'async for'.",
            suggestion=suggestion,
        )

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._check_blocking_calls(node)
        self._check_unnecessary_async(node)
        self.generic_visit(node)
