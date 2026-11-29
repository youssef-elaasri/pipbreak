"""Flag uses of APIs that don't exist (or are deprecated) in the *installed* package versions.

The source is parsed statically, but every imported name, attribute chain and call signature
is checked against the real modules importable from the running interpreter - so the answer
depends on exactly what is installed, e.g. pydantic 1.x vs 2.x.

Beyond module-level names, a light flow-insensitive inference tracks what variables hold:
`p = Path(x)` makes `p` a Path, `def f(u: User)` makes `u` a User, and classes defined in the
checked file are modelled from their source, so `p.exist()` and `user.dict()` get checked too.
"""
from __future__ import annotations

import ast
import builtins
import difflib
import importlib
import importlib.metadata
import inspect
import os
import re
import sys
import textwrap
import tokenize
import typing
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path

IGNORE_MARKER = "# pipbreak: ignore"
GUARD_ERRORS = {"ImportError", "ModuleNotFoundError", "AttributeError", "NameError", "TypeError",
                "Exception", "BaseException"}
FALLBACK_ERRORS = {"ImportError", "ModuleNotFoundError", "AttributeError"}
SAFE_CLASS_DECORATORS = {"dataclass", "total_ordering", "final", "unique", "runtime_checkable"}
PLAIN_METACLASSES = {"type", "ABCMeta"}

MISSING = object()  # attribute does not exist
UNKNOWN = object()  # module exists but could not be imported; don't guess
# What an attribute access that raises says when the name really is gone, e.g. pydantic's
# "`BaseSettings` has been moved to the `pydantic-settings` package".
MOVED_SIGNAL = re.compile(r"mov(ed|ing)\b|remov|renamed|no longer|deprecat|instead|in favou?r of", re.I)
UNTYPED = object()  # a name in scope whose value we can't infer


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    col: int
    severity: str  # "error" or "warning"
    code: str
    message: str
    target: str = ""  # module whose API this is about; empty for the checked code's own classes


@dataclass(frozen=True)
class Removed:
    """Accessing the attribute raised something other than AttributeError (e.g. a "moved to" error)."""

    reason: str


@dataclass(eq=False)
class LocalClass:
    """A class defined in the file being checked, modelled from its source."""

    node: ast.ClassDef
    name: str
    bases: list = field(default_factory=list)   # real classes or LocalClass
    attrs: set = field(default_factory=set)     # class-body names plus attributes assigned anywhere in it
    closed: bool = True  # False when attributes may come from somewhere we can't see


@dataclass(frozen=True)
class Instance:
    """An object of class `cls` (a real class or a LocalClass).

    `exact` means we saw it constructed, so it can't be a subclass with extra attributes - only
    then do we report attributes as missing. `declared` means the code itself says what it is (a
    type hint, a return annotation, an `isinstance` check): a method missing from that class is
    a warning, since the code promised that class.
    """

    cls: object
    exact: bool
    declared: bool = False


@dataclass(frozen=True)
class BoundMethod:
    func: object
    drop_first: bool  # signature still includes self


class Environment:
    """Resolves modules and attributes against whatever is installed in this interpreter."""

    def __init__(self):
        self._modules: dict[str, object] = {}
        self._dists: dict[str, list[str]] | None = None

    def module(self, name: str):
        """Return the module, None if it doesn't exist, or UNKNOWN if it exists but failed to import."""
        if name not in self._modules:
            try:
                self._modules[name] = importlib.import_module(name)
            except ModuleNotFoundError as exc:
                missing = exc.name or ""
                is_ours = name == missing or name.startswith(missing + ".")
                self._modules[name] = None if is_ours else UNKNOWN
            except BaseException:  # the module itself crashed on import; not our call to make
                self._modules[name] = UNKNOWN
        return self._modules[name]

    def member(self, obj, name: str):
        """Look up `obj.name`, falling back to importing a submodule when obj is a package.

        UNKNOWN when the lookup crashed for a reason other than the name being gone, e.g. a
        Django module that needs settings, or a submodule that needs a system library (GDAL).
        """
        try:
            return getattr(obj, name)
        except AttributeError:
            pass
        except Exception as exc:
            reason = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
            return Removed(reason) if MOVED_SIGNAL.search(reason) else UNKNOWN
        if inspect.ismodule(obj):
            sub = self.module(f"{obj.__name__}.{name}")
            if sub is not None:
                return sub
            if name in stub_names(obj) or name in conditional_names(obj) or name in assigned_from_outside(obj):
                return UNKNOWN
        return MISSING

    def label(self, module_name: str) -> str:
        """Human-readable version of whatever provides module_name, e.g. 'pydantic==2.9.2'."""
        top = module_name.split(".")[0]
        if top in sys.stdlib_module_names or top == "builtins":
            return f"Python {sys.version_info.major}.{sys.version_info.minor}"
        if self._dists is None:
            self._dists = module_distributions()
        dist = distribution_of(self._dists, module_name)
        if dist:
            try:
                return f"{dist}=={importlib.metadata.version(dist)}"
            except importlib.metadata.PackageNotFoundError:
                pass
        return top


_stub_cache: dict[str, set[str]] = {}


def stub_names(module) -> set[str]:
    """Names a module's .pyi stub declares. They exist at runtime even when the module fills them
    in later: alembic.context gets `config` when a migration runs."""
    file = getattr(module, "__file__", None)
    if not isinstance(file, str) or not file.endswith(".py"):
        return set()
    if file not in _stub_cache:
        try:
            tree = ast.parse(Path(file + "i").read_text(encoding="utf-8"))
        except (OSError, SyntaxError, ValueError):
            tree = None
        names = set()
        for node in tree.body if tree else ():
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                names.add(node.target.id)
            elif isinstance(node, ast.Assign):
                names |= {t.id for t in node.targets if isinstance(t, ast.Name)}
        _stub_cache[file] = names
    return _stub_cache[file]


_conditional_cache: dict[str, set[str]] = {}


def conditional_names(module) -> set[str]:
    """Names a module only defines on some platforms or versions, so their absence here proves
    nothing: tornado.netutil defines `bind_unix_socket` under `if hasattr(socket, "AF_UNIX"):`."""
    file = getattr(module, "__file__", None)
    if not isinstance(file, str) or not file.endswith(".py"):
        return set()
    if file not in _conditional_cache:
        try:
            with tokenize.open(file) as f:
                tree = ast.parse(f.read())
        except (OSError, SyntaxError, ValueError, UnicodeDecodeError):
            tree = None
        names: set[str] = set()
        if tree is not None:
            flags = feature_flags(tree)

            def defined(stmts):
                for stmt in stmts:
                    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        names.add(stmt.name)
                    elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                        names.update(n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name))
                    elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
                        names.update((a.asname or a.name).split(".")[0] for a in stmt.names)
                    elif isinstance(stmt, ast.If):
                        defined(stmt.body)
                        defined(stmt.orelse)
                    elif isinstance(stmt, ast.Try):
                        defined(stmt.body)
                        for handler in stmt.handlers:
                            defined(handler.body)

            def visit(stmts):
                for stmt in stmts:
                    if isinstance(stmt, ast.If):
                        if is_feature_probe(stmt.test, flags):
                            defined(stmt.body)
                            defined(stmt.orelse)
                        else:
                            visit(stmt.body)
                            visit(stmt.orelse)
                    elif isinstance(stmt, ast.Try) and caught_names(stmt) & GUARD_ERRORS:
                        defined(stmt.body)
                        for handler in stmt.handlers:
                            defined(handler.body)

            visit(tree.body)
        _conditional_cache[file] = names
    return _conditional_cache[file]


_assigned_cache: dict[str, dict[str, set[str]]] = {}
ATTRIBUTE_STORE = re.compile(r"\b(\w+)\.(\w+)[ \t]*=(?!=)")


def assigned_from_outside(module) -> set[str]:
    """Attributes other modules of the same package set on this one at runtime: Django's test
    setup does `mail.outbox = []`, so `django.core.mail.outbox` exists while tests run.

    Each package is read once, into {module's last name: attributes stored on it}.
    """
    name = getattr(module, "__name__", "")
    top, _, rest = name.partition(".")
    if not rest:
        return set()
    if top not in _assigned_cache:
        index: dict[str, set[str]] = defaultdict(set)
        root = getattr(sys.modules.get(top), "__file__", None)
        if isinstance(root, str) and os.path.basename(root) == "__init__.py":
            for i, path in enumerate(Path(root).parent.rglob("*.py")):
                if i >= 3000:  # huge packages (torch): not worth reading everything
                    break
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                for owner, attr in ATTRIBUTE_STORE.findall(text):
                    index[owner].add(attr)
        _assigned_cache[top] = index
    return _assigned_cache[top].get(name.rsplit(".", 1)[-1], set())


def packages_distributions() -> dict[str, list[str]]:
    """Top-level module -> distributions providing it.

    importlib.metadata's version only reads top_level.txt before Python 3.11, and wheels built
    with flit (Jinja2 3.1, Werkzeug 3) don't have one - so infer from RECORD, as 3.11 does.
    """
    found: dict[str, list[str]] = defaultdict(list)
    for dist in importlib.metadata.distributions():
        name = dist.metadata["Name"]
        if not name:
            continue
        tops = set((dist.read_text("top_level.txt") or "").split())
        for path in dist.files or ():
            if len(path.parts) == 1 and path.suffix == ".py":
                tops.add(path.stem)
            elif len(path.parts) > 1 and "." not in path.parts[0] and path.parts[0] != "__pycache__":
                tops.add(path.parts[0])
        for top in tops:
            if name not in found[top]:
                found[top].append(name)
    return dict(found)


def module_distributions() -> dict[str, list[str]]:
    """Every package path ("zope", "zope.interface") -> distributions providing files under it.

    Namespace packages are shared: zope.event and zope.interface both install under `zope`, so
    only the full dotted path says which one a module belongs to.
    """
    found = {top: list(dists) for top, dists in packages_distributions().items()}
    for dist in importlib.metadata.distributions():
        name = dist.metadata["Name"]
        for path in dist.files or ():
            if not name or path.suffix != ".py" or "." in path.parts[0]:
                continue
            parts = path.parts[:-1] if path.stem == "__init__" else (*path.parts[:-1], path.stem)
            for i in range(2, len(parts) + 1):
                dists = found.setdefault(".".join(parts[:i]), [])
                if name not in dists:
                    dists.append(name)
    return found


def distribution_of(dists: dict[str, list[str]], module_name: str) -> str | None:
    """The distribution a module comes from: the longest package path only one distribution provides."""
    parts = module_name.split(".")
    for i in range(len(parts), 0, -1):
        candidates = dists.get(".".join(parts[:i]))
        if candidates and (len(candidates) == 1 or i == 1):
            return min(candidates)  # not candidates[0]: their order is the filesystem's, so differs across OSes
    return None


def owner_module(obj) -> str:
    if inspect.ismodule(obj):
        return obj.__name__
    return getattr(obj, "__module__", None) or "builtins"


def deprecation_note(obj) -> str | None:
    """PEP 702 `@deprecated` marker or a Sphinx `.. deprecated::` note on the object itself."""
    try:
        return _deprecation_note(obj)
    except Exception:  # live proxies (flask.request & co.) raise when inspected out of context
        return None


def _deprecation_note(obj) -> str | None:
    try:
        own = vars(obj)
    except TypeError:
        own = {}
    note = own.get("__deprecated__")
    if isinstance(note, str):
        # torch: `current_device_idx = deprecated("Use `current_device_index` instead")(current_device_index)`
        # marks the function itself, so the replacement looks deprecated too.
        return None if recommends_itself(obj, note) else note or "deprecated"
    doc = own.get("__doc__") if inspect.isclass(obj) else getattr(obj, "__doc__", None)
    if not isinstance(doc, str):
        return None
    lines = inspect.cleandoc(doc).splitlines()
    if not lines:
        return None
    # typing.List & co. are "deprecated aliases" with no removal planned; everyone still uses them.
    if lines[0].startswith("Deprecated alias") and owner_module(obj) in ("typing", "typing_extensions"):
        return None
    if lines[0].lower().startswith("deprecated"):
        return lines[0]
    # A module docstring documents its members too (numpy.typing: "NBitBase is deprecated").
    if inspect.ismodule(obj):
        return None
    # Only a top-level directive; an indented one belongs to a parameter, not the object.
    for i, line in enumerate(lines):
        if line.startswith(".. deprecated::"):
            body = [line.removeprefix(".. deprecated::").strip()]
            body += [rest.strip() for rest in lines[i + 1:i + 4] if rest.startswith((" ", "\t"))]
            note = " ".join(filter(None, body))
            # "Use of argument(s) {'maxiter'} by position is deprecated", "The "autocommit" execution
            # option is deprecated" - a way of calling it, not the object itself.
            if re.search(r"\b(argument|parameter|keyword|option)", note, re.I) or quotes_a_parameter(obj, note):
                return None
            # attr.s: ".. deprecated:: 18.2.0 ``__lt__`` ... now raise a DeprecationWarning if the
            # classes compared are subclasses" - a changelog entry about behaviour, not the object.
            # Real notes say what to do instead, or nothing beyond the version.
            if not re.fullmatch(r"[\d.]*", note) and not DEPRECATION_SIGNAL.search(note):
                return None
            # sympy: "Using ``integrate()`` with Poly is deprecated", "``sympify(obj)`` falls back to
            # ``str(obj)`` ... but this is deprecated" - one way of using it, not the object.
            if BEHAVIOUR_NOTE.search(note) or recommends_itself(obj, note):
                return None
            return note
    return None


DEPRECATION_SIGNAL = re.compile(
    r"remov|instead|in favou?r of|available as|legacy|should not be used|obsolete|replac|supersed"
    r"|no longer|not recommended|\buse\b|\b(is|are|has been|have been) deprecated|deprecated (since|in|and)",
    re.I)


BEHAVIOUR_NOTE = re.compile(r"^[\d.]*\s*[A-Z][a-z]+ing\b[^.]*\bwith\b|\bfalls? back\b|\bthis (behaviou?r )?is deprecated",
                            re.I)


def recommends_itself(obj, note: str) -> bool:
    """The note names the object as the replacement: it's about an alias of it. ("Use
    ``newmod.func`` instead" on oldmod.func is a real move, so a qualifier must match.)"""
    name = getattr(obj, "__name__", None)
    if not isinstance(name, str) or not name.isidentifier():
        return False
    for m in re.finditer(rf"\b(?:use|in favou?r of)\s+(\S*?)\b{re.escape(name)}\b", note, re.I):
        qualifier = re.split(r"[`:~]", m.group(1))[-1].strip(".")
        if not qualifier:
            return True
        own = f"{owner_module(obj)}.{getattr(obj, '__qualname__', name)}"
        if f"{qualifier}.{name}" in own:
            return True
    return False


def quotes_a_parameter(obj, note: str) -> bool:
    """attrs.define: "*hash* is deprecated in favor of *unsafe_hash*"; sqlalchemy.orm.join: "a string
    relationship name for the "onclause" is deprecated" - the note names one of its parameters."""
    try:
        params = inspect.signature(obj).parameters
    except (TypeError, ValueError):
        return False
    quoted = set(re.findall(r"""[*`"']+(\w+)[*`"']+""", note))
    return bool(quoted & set(params))


def suggest(name: str, candidates) -> str:
    public = [c for c in candidates if not c.startswith("_")]
    match = difflib.get_close_matches(name, public, n=1, cutoff=0.6)
    return f" Did you mean '{match[0]}'?" if match else ""


def moved_to(owner, name: str, what: str) -> str:
    """Names often move into a submodule (collections.Mapping -> collections.abc.Mapping)."""
    if not inspect.ismodule(owner) or name.startswith("_"):
        return ""
    for attr in dir(owner):
        if attr.startswith("_"):
            continue
        try:
            sub = getattr(owner, attr, None)
            if (inspect.ismodule(sub) and sub.__name__ == f"{owner.__name__}.{attr}" and not is_runtime_namespace(sub)
                    and hasattr(sub, name)):
                return f" Did you mean '{what}.{attr}.{name}'?"
        except Exception:  # lazy attributes import on access (six.moves.tkinter without Tk)
            continue
    return ""


def decorator_name(node: ast.expr) -> str:
    if isinstance(node, ast.Call):
        return decorator_name(node.func)
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


# -- what instances of a real class can have --------------------------------------------------

def mro_without_object(cls) -> list:
    return [c for c in getattr(cls, "__mro__", ()) if c is not object]


BUILTIN_PROXIES = {super, type, type(sys)}


def custom_hook(cls, hook: str) -> bool:
    """Whether the class overrides attribute lookup. Many builtin types (dict, list) expose the
    generic lookup in their own __dict__, which doesn't count."""
    for c in mro_without_object(cls):
        if hook in vars(c) and (c.__module__ != "builtins" or c in BUILTIN_PROXIES):
            return True
    return False


def is_proxy(cls) -> bool:
    """__getattribute__ overrides every lookup (super, proxies), so the class tells us nothing."""
    return custom_hook(cls, "__getattribute__")


def is_runtime_namespace(module) -> bool:
    """A module-like object no file defines, filled in at runtime: `torch.ops.fbgemm` gets its
    operators when fbgemm_gpu loads. (Lazy-loading packages like transformers have a __spec__;
    wrappers like cryptography's deprecation proxy around OpenSSL.crypto pass on a real __file__.)"""
    if getattr(module, "__spec__", None) is not None or not custom_hook(type(module), "__getattr__"):
        return False
    try:
        file = getattr(module, "__file__", None)
    except Exception:
        file = None
    return not (isinstance(file, str) and os.path.isfile(file))


_placeholder_cache: dict = {}


def is_placeholder(func) -> bool:
    """A base-class hook subclasses replace: abstract, or only raising NotImplementedError
    (nn.Module.forward). Its signature says nothing about the subclass the call reaches."""
    try:
        if getattr(func, "__isabstractmethod__", False):
            return True
        return _placeholder_cache[func]
    except (KeyError, TypeError):
        pass
    except Exception:  # live proxies raise when inspected
        return False
    result = False
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    except Exception:  # no source (C, builtins), or an object that raises when inspected
        tree = None
    if tree and tree.body and isinstance(tree.body[0], (ast.FunctionDef, ast.AsyncFunctionDef)):
        body = [s for s in tree.body[0].body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]
        result = (len(body) == 1 and isinstance(body[0], ast.Raise) and body[0].exc is not None
                  and "NotImplementedError" in ast.unparse(body[0].exc))
    try:
        _placeholder_cache[func] = result
    except TypeError:
        pass
    return result


def on_self(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and node.id in ("self", "cls")


def is_self_dict(node: ast.AST) -> bool:
    """`self.__dict__` or `vars(self)`."""
    if isinstance(node, ast.Attribute):
        return node.attr == "__dict__" and on_self(node.value)
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "vars"
            and bool(node.args) and on_self(node.args[0]))


def assigned_attrs(tree: ast.AST) -> set[str] | None:
    """Attribute names a class's source assigns, or None if it sets its own attributes dynamically."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id == "setattr" and node.args and on_self(node.args[0]):
                return None
            if isinstance(func, ast.Attribute) and func.attr == "__setattr__":
                return None
            # self.__dict__.update(...) / vars(self).setdefault(...)
            if isinstance(func, ast.Attribute) and func.attr in ("update", "setdefault") and is_self_dict(func.value):
                return None
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store) and is_self_dict(node.value):
            return None
        if isinstance(node, ast.Attribute):
            if node.attr == "__dict__" and on_self(node.value) and isinstance(node.ctx, ast.Store):
                return None
            if isinstance(node.ctx, ast.Store):
                names.add(node.attr)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


_instance_attrs_cache: dict = {}


def subclass_defines(cls, attr: str, limit: int = 2000) -> bool:
    """Whether a loaded subclass of cls has `attr`."""
    seen: set[int] = set()
    todo = [cls]
    while todo and len(seen) < limit:
        current = todo.pop()
        try:
            subs = type.__subclasses__(current) if isinstance(current, type) else []
        except TypeError:
            continue
        for sub in subs:
            if id(sub) in seen:
                continue
            seen.add(id(sub))
            try:
                if attr in vars(sub):
                    return True
            except TypeError:
                pass
            todo.append(sub)
    return False


def instance_attrs(cls) -> tuple[set[str], bool] | None:
    """Attribute names an instance of cls can have, and whether that list is certain.

    Certain when instances have no __dict__ (__slots__ or C types). Otherwise it's read from the
    attribute assignments in the class source. None when we can't tell.
    """
    try:
        return _instance_attrs_cache[cls]
    except (KeyError, TypeError):
        pass
    result = _instance_attrs(cls)
    try:
        _instance_attrs_cache[cls] = result
    except TypeError:
        pass
    return result


def _instance_attrs(cls):
    mro = mro_without_object(cls)
    if custom_hook(cls, "__getattr__") or custom_hook(cls, "__getattribute__"):
        return None
    names = set(dir(cls))
    if getattr(cls, "__dictoffset__", 1) == 0:
        return names, True
    for c in mro:
        # typing.Generic/Protocol and abc.ABC set no instance attributes, and on Python 3.12+
        # Generic has no source to read: SQLAlchemy's Engine derives from it.
        if c.__module__ in ("builtins", "typing", "abc", "_collections_abc", "collections.abc"):
            continue
        try:
            found = assigned_attrs(ast.parse(textwrap.dedent(inspect.getsource(c))))
        except (OSError, TypeError, SyntaxError):
            return None
        if found is None:
            return None
        names |= found
    for attr in ("__dataclass_fields__", "__attrs_attrs__", "_fields", "model_fields", "__fields__"):
        declared = getattr(cls, attr, None)
        if isinstance(declared, dict):
            names |= set(declared)
        elif isinstance(declared, (tuple, list)):
            names |= {d if isinstance(d, str) else getattr(d, "name", "") for d in declared}
    return names, False


def accepts_any_keyword(cls) -> bool:
    """Whether the class's own __init__ (not pydantic's) takes **kwargs."""
    owner = next((c for c in mro_without_object(cls) if "__init__" in vars(c)), None)
    if owner is None or owner.__module__.split(".")[0] in ("pydantic", "pydantic_core", "builtins"):
        return False
    try:
        params = inspect.signature(vars(owner)["__init__"]).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


def bind(cls, attr: str, value):
    """What `instance.attr` gives: a bound method, a property's annotated type, or unknown."""
    raw = next((vars(c)[attr] for c in getattr(cls, "__mro__", ()) if attr in vars(c)), MISSING)
    if isinstance(raw, (staticmethod, classmethod)):
        return BoundMethod(value, drop_first=False)
    if isinstance(raw, property):
        return return_type(raw.fget) if raw.fget else None
    if inspect.isfunction(raw):
        return BoundMethod(value, drop_first=True)
    if inspect.ismethoddescriptor(raw):
        # C methods usually list self, but some extensions' (PyO3's) signatures leave it out
        return BoundMethod(value, drop_first=first_parameter(value) in ("self", "cls"))
    return None


def first_parameter(func) -> str | None:
    try:
        return next(iter(inspect.signature(func).parameters), None)
    except (TypeError, ValueError):
        return "self"  # unknown: check_call can't read it either


_return_cache: dict = {}


def return_type(func):
    """Instance of the function's annotated return class, if it has a plain one."""
    try:
        if func in _return_cache:
            return _return_cache[func]
    except TypeError:
        return None
    try:
        ret = typing.get_type_hints(func).get("return")
    except Exception:
        ret = None
    result = Instance(ret, exact=False, declared=True) if inspect.isclass(ret) and ret is not type(None) else None
    _return_cache[func] = result
    return result


DYNAMIC_IMPORTS = {"import_module", "import_optional_dependency"}


def is_dynamic_import(func) -> bool:
    """importlib.import_module, or a project's own optional-import helper (pandas, xarray...)."""
    if func is importlib.import_module:
        return True
    return inspect.isfunction(func) and func.__name__ in DYNAMIC_IMPORTS


def plain_metaclass(cls) -> bool:
    """Custom metaclasses (ORMs, pydantic, enums) add attributes we can't see in the source."""
    return all(type(c).__name__ in PLAIN_METACLASSES for c in getattr(cls, "__mro__", ()))


# -- guards: code that only runs where an API is known to exist -------------------------------

def is_feature_probe(test: ast.AST, flags: set[str] = frozenset()) -> bool:
    """Conditions that mean "this code only runs where the API exists": hasattr, platform, version...

    `flags` are names previously assigned from such a condition, e.g. `HAVE_FORK = hasattr(os, "fork")`.
    """
    for n in ast.walk(test):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("hasattr", "getattr"):
            return True
        # `if is_torch_npu_available(): torch.npu...` - backends that plugins add at runtime.
        if isinstance(n, ast.Call) and AVAILABILITY_CHECK.fullmatch(decorator_name(n.func)):
            return True
        # `if "_arg2scope" in cs_fields:` - anyio picks the CallSpec fields of the pytest it runs on.
        if (isinstance(n, ast.Compare) and isinstance(n.left, ast.Constant) and isinstance(n.left.value, str)
                and n.left.value.isidentifier() and any(isinstance(op, (ast.In, ast.NotIn)) for op in n.ops)
                and any(lists_members(c) for c in n.comparators)):
            return True
        if isinstance(n, ast.Name) and (n.id in flags or n.id == "TYPE_CHECKING"):
            return True
        if isinstance(n, ast.Attribute) and n.attr in flags:
            return True
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name):
            if n.attr == "TYPE_CHECKING":
                return True
            if n.value.id == "sys" and n.attr in ("platform", "version_info", "implementation"):
                return True
            if (n.value.id, n.attr) == ("os", "name") or n.value.id == "platform":
                return True
        # Library version checks: `np_version >= parse_version("1.25")`, `_vers >= (2,)`,
        # `werkzeug_major < 2`...
        if isinstance(n, ast.Compare) and any(is_version_operand(o) for o in (n.left, *n.comparators)):
            return True
    return False


AVAILABILITY_CHECK = re.compile(r"\w*_?(available|installed|supported)|has_\w+")
MEMBER_WORDS = {"fields", "field", "attrs", "attributes", "dir", "vars", "dict", "params", "parameters",
                "signature", "sig", "members", "annotations"}


def lists_members(node: ast.AST) -> bool:
    """`cs_fields`, `dir(obj)`, `sig.parameters`, `cls.__dict__`: the names an API has."""
    for v in ast.walk(node):
        name = (getattr(v, "id", None) or getattr(v, "attr", None) or "").lower()
        if MEMBER_WORDS & set(name.split("_")):
            return True
    return False


VERSION_WORDS = {"version", "vers", "ver", "major", "minor"}


def is_version_operand(node: ast.AST) -> bool:
    if (isinstance(node, ast.Tuple) and node.elts
            and all(isinstance(e, ast.Constant) and type(e.value) is int for e in node.elts)):
        return True  # (2,), (1, 4)
    for v in ast.walk(node):
        name = (getattr(v, "id", None) or getattr(v, "attr", None) or "").lower()
        if "version" in name or VERSION_WORDS & set(name.split("_")):
            return True
    return False


def caught_names(node: ast.Try) -> set[str]:
    caught = set()
    for handler in node.handlers:
        if handler.type is None:
            caught.add("BaseException")
        for t in ast.walk(handler.type) if handler.type else ():
            if isinstance(t, ast.Name):
                caught.add(t.id)
            elif isinstance(t, ast.Attribute):
                caught.add(t.attr)
    return caught


def feature_flags(tree: ast.Module) -> set[str]:
    """Names assigned from a feature probe, followed through chains like `B = A and x`.

    Names an `except ImportError:` fallback assigns count too: Flask-Limiter sets
    `request_ctx = None` there, then uses the old API under `if request_ctx is None:`.
    """
    assigns = [n for n in ast.walk(tree) if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.value]
    flags: set[str] = set()
    for handler in ast.walk(tree):
        if (isinstance(handler, ast.ExceptHandler) and handler.type is not None
                and {"ImportError", "ModuleNotFoundError"} & {getattr(t, "id", None) or getattr(t, "attr", None)
                                                              for t in ast.walk(handler.type)}):
            for node in ast.walk(handler):
                if isinstance(node, ast.Assign):
                    flags |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    while True:
        found = set()
        remaining = []
        for node in assigns:
            if not is_feature_probe(node.value, flags):
                remaining.append(node)
            else:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in targets:
                    if isinstance(t, ast.Name):
                        found.add(t.id)
                    elif isinstance(t, ast.Attribute):
                        found.add(t.attr)
        if found <= flags:
            return flags
        flags |= found
        assigns = remaining  # an assignment already counted as a probe stays one


def guarded_nodes(tree: ast.Module) -> set[ast.AST]:
    """Nodes that only run when an API is known to exist, so a missing API there is not a bug."""
    flags = feature_flags(tree)
    # A module that bails out early on the wrong platform/version is entirely conditional.
    for stmt in tree.body:
        if (isinstance(stmt, ast.If) and is_feature_probe(stmt.test, flags)
                and any(isinstance(n, ast.Raise) for n in ast.walk(stmt))):
            return set(ast.walk(tree))
    guarded = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.If, ast.IfExp, ast.While)) and is_feature_probe(node.test, flags):
            guarded.update(ast.walk(node))
        elif isinstance(node, ast.BoolOp) and any(is_feature_probe(v, flags) for v in node.values):
            guarded.update(ast.walk(node))
        elif isinstance(node, ast.Try) and caught_names(node) & GUARD_ERRORS:
            for stmt in node.body:
                guarded.update(ast.walk(stmt))
            # `except ImportError: from numpy import RankWarning` - the fallback for other versions.
            for handler in node.handlers:
                if FALLBACK_ERRORS & {getattr(t, "id", None) or getattr(t, "attr", None)
                                      for t in (ast.walk(handler.type) if handler.type else ())}:
                    guarded.update(ast.walk(handler))
    # `if hasattr(Shard, "new"): return Shard.new(...)` then `return Shard._old(...)`: what follows
    # an early exit on a probe is the fallback for the other versions.
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            stmts = getattr(node, field, None)
            if not isinstance(stmts, list):
                continue
            for i, stmt in enumerate(stmts):
                if (isinstance(stmt, ast.If) and not stmt.orelse and is_feature_probe(stmt.test, flags)
                        and isinstance(stmt.body[-1], (ast.Return, ast.Raise, ast.Continue, ast.Break))):
                    # `if not hasattr(encoding, "C"): raise TypeError` checks an argument, not the
                    # environment: after a hasattr exit only the probed object's uses are fallbacks.
                    probed = probed_objects(stmt.test)
                    for rest in stmts[i + 1:]:
                        for n in ast.walk(rest):
                            if not probed or (isinstance(n, (ast.Attribute, ast.Call)) and uses_any(n, probed)):
                                guarded.update(ast.walk(n))
                    break
    # `with suppress(Exception): from x import New; return New` then `from x import old`: what
    # follows a try that returns is the fallback for versions where the try failed.
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            stmts = getattr(node, field, None)
            if isinstance(stmts, list):
                for i, stmt in enumerate(stmts):
                    if is_returning_try(stmt):
                        for rest in stmts[i + 1:]:
                            guarded.update(ast.walk(rest))
                        break
    for func in import_hints(tree):
        guarded.update(ast.walk(func))
    # With `from __future__ import annotations` no annotation is ever evaluated: weblate's
    # `objhash: hashlib._Hash` names a class that only exists in typeshed.
    if any(isinstance(n, ast.ImportFrom) and n.module == "__future__" and any(a.name == "annotations" for a in n.names)
           for n in tree.body):
        for node in ast.walk(tree):
            for ann in annotations_of(node):
                guarded.update(ast.walk(ann))
    return guarded


def annotations_of(node: ast.AST) -> list[ast.expr]:
    if isinstance(node, ast.arg) and node.annotation:
        return [node.annotation]
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.returns:
        return [node.returns]
    if isinstance(node, ast.AnnAssign):
        return [node.annotation]
    return []


def is_returning_try(stmt: ast.AST) -> bool:
    """A `try` or `with suppress(...)` whose body returns, and whose failure falls through."""
    if not isinstance(stmt, (ast.With, ast.Try)) or not isinstance(stmt.body[-1], ast.Return):
        return False
    if isinstance(stmt, ast.With):
        return any(isinstance(item.context_expr, ast.Call)
                   and decorator_name(item.context_expr.func).endswith("suppress") for item in stmt.items)
    if isinstance(stmt, ast.Try):
        return bool(stmt.handlers) and all(
            not any(isinstance(n, (ast.Return, ast.Raise)) for n in h.body) for h in stmt.handlers)
    return False


def probed_objects(test: ast.AST) -> set[str]:
    """The objects a condition's hasattr/getattr calls look at: `hasattr(Shard, "x")` -> {"Shard"}."""
    return {ast.unparse(n.args[0]) for n in ast.walk(test)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("hasattr", "getattr")
            and n.args}


def uses_any(node: ast.AST, objects: set[str]) -> bool:
    """`Shard._old(...)` or `Shard._old` uses Shard."""
    target = node.func if isinstance(node, ast.Call) else node
    if not isinstance(target, ast.Attribute):
        return False
    base = ast.unparse(target.value)
    return any(base == o or base.startswith(o + ".") for o in objects)


def import_hints(tree: ast.Module) -> list[ast.FunctionDef]:
    """Module-level functions that only import things and that nothing in the module calls.

    They exist for freezers like PyInstaller and cx_Freeze, which follow static imports - cffi's
    `_workaround_for_static_import_finders()` imports pycparser modules that pycparser 3 removed,
    but "this function is never called".
    """
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    used |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    used |= {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}  # __all__
    hints = []
    for stmt in tree.body:
        if not isinstance(stmt, ast.FunctionDef) or stmt.name in used or stmt.decorator_list:
            continue
        body = [s for s in stmt.body
                if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)) and not isinstance(s, ast.Pass)]
        if body and all(isinstance(s, (ast.Import, ast.ImportFrom)) for s in body):
            hints.append(stmt)
    return hints


def store_counts(tree: ast.AST) -> Counter:
    """How often each name is bound by something other than an import."""
    counts = Counter()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            counts[node.id] += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            counts[node.name] += 1
        elif isinstance(node, ast.arg):
            counts[node.arg] += 1
        elif isinstance(node, ast.ExceptHandler) and node.name:
            counts[node.name] += 1
    return counts


def is_mangled(name: str) -> bool:
    return name.startswith("__") and not name.endswith("__")


def walk_scope(body: list[ast.AST]):
    """ast.walk over one scope's statements (parents first), not descending into nested scopes."""
    stack = list(reversed(body))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            stack.extend(reversed(list(ast.iter_child_nodes(node))))


def same(values: list) -> object:
    first = values[0]
    if first is None or first is UNTYPED:
        return UNTYPED
    for v in values[1:]:
        if not (v is first or (type(v) is Instance and v == first)):
            return UNTYPED
    return first


class FileChecker(ast.NodeVisitor):
    def __init__(self, env: Environment, path: str, source: str, local: set[str]):
        self.env = env
        self.path = path
        self.lines = source.splitlines()
        self.local = local
        self.tree = ast.parse(source, filename=path)
        self.bindings: dict[str, object] = {}
        self.imported: dict[tuple[int, str], object] = {}  # (import node, name) -> what it binds
        self.in_functions: set[int] = set()
        self.local_classes: dict[str, LocalClass] = {}
        self.scopes: list[dict] = []
        self.class_stack: list[LocalClass | None] = []
        self.class_names: list[str] = []  # lexically enclosing classes, for name mangling
        self.findings: list[Finding] = []
        self.guarded = guarded_nodes(self.tree)
        self.stores = store_counts(self.tree)
        self.use_builtins = not any(isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names)
                                    for n in ast.walk(self.tree))
        self.call_funcs = {id(n.func) for n in ast.walk(self.tree) if isinstance(n, ast.Call)}
        self.quiet = 0  # >0 while inferring scopes: resolve without reporting
        self._memo: dict[int, object] = {}
        self._seen: set[tuple] = set()

    def run(self) -> list[Finding]:
        # An import inside a function binds the name there only: torch/_numpy imports
        # `torch._numpy as np` at the top and `numpy as np` inside a few functions.
        self.in_functions = {id(n) for f in ast.walk(self.tree) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
                             for n in ast.walk(f) if n is not f}
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                self.check_import(node, node in self.guarded)
            elif isinstance(node, ast.ImportFrom):
                self.check_import_from(node, node in self.guarded)
        for name in self.stores:
            self.bindings.pop(name, None)
        self.build_local_classes()
        self.visit(self.tree)
        return sorted(self.findings, key=lambda f: (f.line, f.col))

    # -- reporting ------------------------------------------------------------------------

    def report(self, node: ast.AST, severity: str, code: str, message: str, target: str = ""):
        if self.quiet:
            return
        line = self.lines[node.lineno - 1] if node.lineno <= len(self.lines) else ""
        key = (node.lineno, node.col_offset, code, message)
        if IGNORE_MARKER in line or key in self._seen or (code != "API101" and node in self.guarded):
            return
        self._seen.add(key)
        self.findings.append(Finding(self.path, node.lineno, node.col_offset + 1, severity, code, message,
                                     target))

    def report_missing_module(self, node: ast.AST, name: str):
        parent, _, child = name.rpartition(".")
        parent_mod = self.env.module(parent) if parent else None
        if parent_mod is None or parent_mod is UNKNOWN:
            top = name.split(".")[0]
            self.report(node, "error", "API001", f"package '{top}' is not installed in this environment")
        elif getattr(parent_mod, "__file__", None) is None and hasattr(parent_mod, "__path__"):
            # A namespace package has no contents of its own: llama_index.llms.langchain is a separate
            # distribution that isn't installed, not something llama-index-llms-openai removed.
            self.report(node, "error", "API001", f"package '{name}' is not installed in this environment")
        else:
            hint = suggest(child, dir(parent_mod))
            self.report(node, "error", "API001",
                        f"module '{name}' does not exist in {self.env.label(parent)}.{hint}", parent)

    def report_missing_member(self, node: ast.AST, owner, name: str, value, what: str):
        module = owner_module(owner)
        if re.search(r"(^|\.)six\.moves\b", module):  # its contents depend on the platform (winreg)
            return
        if inspect.ismodule(owner) and getattr(owner, "__file__", None) is None and hasattr(owner, "__path__"):
            # `from google.cloud import storage`: a namespace package has no contents of its own,
            # so the name is a distribution that isn't installed (google-cloud-storage).
            self.report(node, "error", "API001", f"package '{owner.__name__}.{name}' is not installed in this environment")
            return
        where = self.env.label(module)
        if type(value) is Removed:
            self.report(node, "error", "API002", f"'{what}.{name}' is not available in {where}: {value.reason}",
                        module)
        else:
            hint = moved_to(owner, name, what) or suggest(name, dir(owner))
            self.report(node, "error", "API002", f"'{what}' has no attribute '{name}' in {where}.{hint}", module)

    def check_deprecated(self, node: ast.AST, value, display: str):
        note = deprecation_note(value)
        if note:
            module = owner_module(value)
            self.report(node, "warning", "API101",
                        f"'{display}' is deprecated in {self.env.label(module)}: {note}", module)

    # -- imports --------------------------------------------------------------------------

    def is_local(self, module_name: str) -> bool:
        # Entries may be dotted: a distribution in a shared namespace owns `zope.interface`, not `zope`.
        parts = module_name.split(".")
        return any(".".join(parts[:i]) in self.local for i in range(1, len(parts) + 1))

    def check_import(self, node: ast.Import, guarded: bool):
        for alias in node.names:
            if self.is_local(alias.name):
                continue
            mod = self.env.module(alias.name)
            if mod is None:
                if not guarded:
                    self.report_missing_module(node, alias.name)
                continue
            if mod is UNKNOWN:
                continue
            if alias.asname:
                self.bind_import(node, alias.asname, mod)
            else:
                top = alias.name.split(".")[0]
                top_mod = self.env.module(top)
                if top_mod is not None and top_mod is not UNKNOWN:
                    self.bind_import(node, top, top_mod)

    def bind_import(self, node: ast.AST, name: str, value):
        self.imported[(id(node), name)] = value
        if id(node) not in self.in_functions:
            self.bindings[name] = value

    def check_import_from(self, node: ast.ImportFrom, guarded: bool):
        if node.level or not node.module or self.is_local(node.module):
            return
        mod = self.env.module(node.module)
        if mod is None:
            if not guarded:
                self.report_missing_module(node, node.module)
            return
        if mod is UNKNOWN:
            return
        for alias in node.names:
            if alias.name == "*":
                continue
            value = self.env.member(mod, alias.name)
            if value is UNKNOWN:
                continue
            if value is MISSING or type(value) is Removed:
                if not guarded:
                    self.report_missing_member(node, mod, alias.name, value, node.module)
                continue
            self.check_deprecated(node, value, f"{node.module}.{alias.name}")
            self.bind_import(node, alias.asname or alias.name, value)

    # -- classes defined in this file -----------------------------------------------------

    def build_local_classes(self):
        defs = [n for n in ast.walk(self.tree) if isinstance(n, ast.ClassDef)]
        defined = Counter(d.name for d in defs)
        for d in defs:
            # Only classes whose name means exactly one thing in this file.
            if defined[d.name] == 1 and self.stores[d.name] == 1:
                self.local_classes[d.name] = LocalClass(d, d.name)
        self.quiet += 1
        try:
            for local in self.local_classes.values():
                self.model_local_class(local)
        finally:
            self.quiet -= 1

    def model_local_class(self, local: LocalClass):
        d = local.node
        for n in walk_scope(d.body):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                local.attrs.add(n.name)
            elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                local.attrs.add(n.id)
        dynamic = assigned_attrs(d)
        local.attrs |= dynamic or set()
        if (dynamic is None or {"__getattr__", "__getattribute__"} & local.attrs or d.keywords
                or any(decorator_name(x) not in SAFE_CLASS_DECORATORS for x in d.decorator_list)):
            local.closed = False
        for base in d.bases:
            resolved = self.resolve(base)
            if type(resolved) is LocalClass or inspect.isclass(resolved):
                local.bases.append(resolved)
                if inspect.isclass(resolved) and not plain_metaclass(resolved):
                    local.closed = False
            else:
                local.closed = False

    def lookup_local(self, local: LocalClass, attr: str, instance: bool, seen=None):
        """Find attr on a local class. Returns (state, value, owner) with state found/unknown/missing."""
        seen = seen if seen is not None else set()
        if id(local) in seen or attr in local.attrs or attr.startswith("__"):
            return "unknown", None, None
        seen.add(id(local))
        certain = local.closed
        for base in local.bases:
            if type(base) is LocalClass:
                state, value, owner = self.lookup_local(base, attr, instance, seen)
                if state != "missing":
                    return state, value, owner
                continue
            value = self.env.member(base, attr)
            if value is UNKNOWN or type(value) is Removed:
                return "unknown", None, None
            if value is not MISSING:
                return "found", value, base
            if instance:
                known = instance_attrs(base)
                if known is None or attr in known[0]:
                    certain = False
        if hasattr(object, attr):
            return "unknown", None, None
        return ("missing" if certain else "unknown"), None, None

    def local_candidates(self, local: LocalClass, seen=None) -> set[str]:
        seen = seen if seen is not None else set()
        if id(local) in seen:
            return set()
        seen.add(id(local))
        names = set(local.attrs)
        for base in local.bases:
            names |= self.local_candidates(base, seen) if type(base) is LocalClass else set(dir(base))
        return names

    # -- scopes: what each name holds -----------------------------------------------------

    def scope_types(self, body, args=None, owner=None, decorators=()) -> dict:
        """Infer each name bound in a scope; a name bound to different things becomes UNTYPED."""
        scope: dict = {}
        self.scopes.append(scope)
        self.quiet += 1
        try:
            # A few passes so `p = Path(x); q = p.parent` can see p, without trusting outer scopes.
            for _ in range(3):
                sources = self.scope_sources(body, args, owner, decorators)
                result = {name: same(values) for name, values in sources.items()}
                scope.clear()
                scope.update(result)
        finally:
            self.quiet -= 1
            self.scopes.pop()
        return scope

    def scope_sources(self, body, args, owner, decorators) -> dict[str, list]:
        sources: dict[str, list] = defaultdict(list)
        if args is not None:
            positional = args.posonlyargs + args.args
            for a in positional + args.kwonlyargs:
                value = self.annotation_type(a.annotation)
                if (positional and a is positional[0] and a.arg in ("self", "cls") and type(value) is Instance
                        and not value.exact):
                    # `def muldelete(self: BaseView, ...)` in a mixin: the methods it calls come
                    # from the class it's mixed into, not from the annotated base.
                    value = Instance(value.cls, exact=False)
                sources[a.arg].append(value)
            for a in (args.vararg, args.kwarg):
                if a:
                    sources[a.arg].append(UNTYPED)
            if owner is not None and positional and positional[0].annotation is None:
                # `self` may be a subclass instance that fills in hooks, so it's never exact. `cls`
                # may be a subclass too; we don't model "some subclass of", so leave it unknown.
                kinds = {decorator_name(d) for d in decorators}
                if not kinds & {"staticmethod", "classmethod"}:
                    sources[positional[0].arg] = [Instance(owner, exact=False)]
        handled: set[int] = set()
        for node in walk_scope(body):
            if isinstance(node, ast.Assign):
                value = self.resolve(node.value)
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        handled.add(id(target))
                        sources[target.id].append(value)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                handled.add(id(node.target))
                value = self.annotation_type(node.annotation)
                if value is UNTYPED and node.value is not None:
                    value = self.resolve(node.value)
                sources[node.target.id].append(value)
            elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
                if id(node) not in handled:
                    sources[node.id].append(UNTYPED)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                sources[node.name].append(UNTYPED)
            elif isinstance(node, ast.ClassDef):
                local = self.local_classes.get(node.name)
                sources[node.name].append(local if local is not None and local.node is node else UNTYPED)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    name = alias.asname or alias.name.split(".")[0]
                    if name != "*":
                        # A name the file also binds another way isn't tracked (see run()).
                        tracked = name not in self.stores
                        # An import that failed (`except ImportError: import click._bashcomplete`)
                        # leaves the name as the module level binds it.
                        value = self.imported.get((id(node), name), self.bindings.get(name, UNTYPED))
                        sources[name].append(value if tracked else UNTYPED)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                for name in node.names:
                    sources[name].append(UNTYPED)
            elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
                sources[node.name].append(UNTYPED)
            elif isinstance(node, ast.MatchMapping) and node.rest:
                sources[node.rest].append(UNTYPED)
        return sources

    def annotation_type(self, ann):
        if ann is None:
            return UNTYPED
        if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
            try:
                return self.annotation_type(ast.parse(ann.value, mode="eval").body)
            except SyntaxError:
                return UNTYPED
        if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
            sides = [s for s in (ann.left, ann.right) if not (isinstance(s, ast.Constant) and s.value is None)]
            return self.annotation_type(sides[0]) if len(sides) == 1 else UNTYPED
        if isinstance(ann, ast.Subscript) and self.resolve(ann.value) is typing.Optional:
            return self.annotation_type(ann.slice)
        resolved = self.resolve(ann)
        if type(resolved) is LocalClass or inspect.isclass(resolved):
            return Instance(resolved, exact=False, declared=True)
        return UNTYPED

    def lookup_name(self, name: str):
        for scope in reversed(self.scopes):
            if name in scope:
                value = scope[name]
                return None if value is UNTYPED else value
        if name in self.local_classes:
            return self.local_classes[name]
        if name in self.bindings:
            return self.bindings[name]
        if self.use_builtins and name not in self.stores and hasattr(builtins, name):
            return getattr(builtins, name)
        return None

    # -- resolving expressions ------------------------------------------------------------

    def resolve(self, expr: ast.expr):
        """Resolve an expression to a module, class, LocalClass, Instance, function or None (unknown).

        Reports the first link of an attribute chain that doesn't exist.
        """
        if not self.quiet and id(expr) in self._memo:
            return self._memo[id(expr)]
        try:
            if isinstance(expr, ast.Name):
                value = self.lookup_name(expr.id)
            elif isinstance(expr, ast.Call):
                value = self.call_result(expr)
            elif isinstance(expr, ast.Attribute) and self.class_names and is_mangled(expr.attr):
                # `Socket.__handle` in a class body is really `Socket._Admin__handle`, set elsewhere.
                value = None
            elif isinstance(expr, ast.Attribute):
                base = self.resolve(expr.value)
                value = None if base is None else self.resolve_member(expr, base)
            else:
                value = None
        except Exception:
            # Inspecting live objects can run arbitrary code (proxies, lazy objects) that raises.
            value = None
        if not self.quiet:
            self._memo[id(expr)] = value
        return value

    def call_result(self, call: ast.Call):
        func = self.resolve(call.func)
        if type(func) is LocalClass:
            return Instance(func, exact=func.closed)
        if inspect.isclass(func):
            # A metaclass with its own __call__ (Enum("A", ...)) may not return an instance.
            return Instance(func, exact=type(func).__call__ is type.__call__)
        if type(func) is BoundMethod:
            return return_type(func.func)
        if is_dynamic_import(func):
            return self.dynamic_import(call)
        if func is not None and not type(func) is Instance and callable(func):
            return return_type(func)
        return None

    def dynamic_import(self, call: ast.Call):
        """`importlib.import_module("x")` or pandas' `import_optional_dependency("x")` gives module x."""
        if not call.args or not isinstance(call.args[0], ast.Constant) or not isinstance(call.args[0].value, str):
            return None
        name = call.args[0].value
        if name.startswith(".") or self.is_local(name) or any(k.arg == "package" for k in call.keywords):
            return None
        module = self.env.module(name)
        return module if inspect.ismodule(module) else None

    def as_reference(self, value):
        if value is None:
            return None
        if inspect.ismodule(value) or inspect.isclass(value) or callable(value):
            return value
        # A module or class attribute holding an object; it may be replaced at runtime.
        return Instance(type(value), exact=False)

    def resolve_member(self, expr: ast.Attribute, base):
        attr = expr.attr
        if inspect.ismodule(base) or inspect.isclass(base):
            value = self.env.member(base, attr)
            if value is UNKNOWN:
                return None
            if value is MISSING and inspect.ismodule(base) and is_runtime_namespace(base):
                return None
            if value is MISSING or type(value) is Removed:
                self.report_missing_member(expr, base, attr, value, ast.unparse(expr.value))
                return None
            self.check_deprecated(expr, value, ast.unparse(expr))
            return self.as_reference(value)
        if type(base) is LocalClass:
            state, value, _ = self.lookup_local(base, attr, instance=False)
            if state == "missing":
                hint = suggest(attr, self.local_candidates(base))
                self.report(expr, "error", "API002", f"class '{base.name}' has no attribute '{attr}'.{hint}")
            elif state == "found":
                self.check_deprecated(expr, value, f"{base.name}.{attr}")
                return self.as_reference(value)
            return None
        if type(base) is Instance:
            return self.instance_member(expr, base)
        return None

    def instance_member(self, expr: ast.Attribute, inst: Instance):
        cls, attr = inst.cls, expr.attr
        if type(cls) is LocalClass:
            state, value, owner = self.lookup_local(cls, attr, instance=True)
            if state == "found":
                self.check_deprecated(expr, value, f"{cls.name}.{attr}")
                return bind(owner, attr, value)
            if state == "missing" and inst.exact:
                hint = suggest(attr, self.local_candidates(cls))
                self.report(expr, "warning", "API005",
                            f"'{cls.name}' object has no attribute '{attr}': it is never assigned "
                            f"in the class or its bases.{hint}")
            return None
        if is_proxy(cls):
            return None
        value = self.env.member(cls, attr)
        if value is UNKNOWN or type(value) is Removed:
            return None
        if value is not MISSING:
            self.check_deprecated(expr, value, f"{cls.__name__}.{attr}")
            return bind(cls, attr, value)
        if not inst.exact:
            if inst.declared:
                self.check_declared_method(expr, cls)
            return None
        known = instance_attrs(cls) if not attr.startswith("__") else None
        if known and attr not in known[0]:
            names, certain = known
            where = self.env.label(owner_module(cls))
            hint = suggest(attr, names)
            if certain:
                self.report(expr, "error", "API002",
                            f"'{cls.__name__}' object has no attribute '{attr}' in {where}.{hint}")
            else:
                self.report(expr, "warning", "API005",
                            f"'{cls.__name__}' object may have no attribute '{attr}' in {where}: "
                            f"it is never assigned in the class.{hint}")
        return None

    def check_declared_method(self, expr: ast.Attribute, cls):
        """A method called on a value whose class the code declares, which that class doesn't have.

        Only calls: frameworks attach data attributes to instances from outside the class
        (Django's `request.user`), but hardly ever methods.
        """
        attr = expr.attr
        if id(expr) not in self.call_funcs or attr.startswith("__"):
            return
        # A Protocol only lists what the code needs; implementations have more (jsonschema's
        # Validator and `descend`).
        if getattr(cls, "_is_protocol", False):
            return
        known = instance_attrs(cls)
        if known is None or attr in known[0]:
            return
        # A base class the real objects are subclasses of: parso's `Import` is always an
        # `ImportName` or `ImportFrom`, which define `get_paths`.
        if subclass_defines(cls, attr):
            return
        module = owner_module(cls)
        hint = suggest(attr, known[0])
        self.report(expr, "warning", "API006",
                    f"'{cls.__name__}' has no method '{attr}' in {self.env.label(module)}: "
                    f"the code declares this type (a type hint or isinstance check).{hint}", module)

    # -- visiting -------------------------------------------------------------------------

    def visit_Module(self, node: ast.Module):
        self.scopes = [self.scope_types(node.body)]
        for stmt in node.body:
            self.visit(stmt)

    def visit_ClassDef(self, node: ast.ClassDef):
        for child in node.decorator_list + node.bases + node.keywords:
            self.visit(child)
        local = self.local_classes.get(node.name)
        self.class_stack.append(local if local is not None and local.node is node else None)
        self.class_names.append(node.name)
        for stmt in node.body:
            self.visit(stmt)
        self.class_names.pop()
        self.class_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef):
        for decorator in node.decorator_list:
            self.visit(decorator)
        self.visit(node.args)
        if node.returns:
            self.visit(node.returns)
        owner = self.class_stack[-1] if self.class_stack else None
        self.scopes.append(self.scope_types(node.body, node.args, owner, node.decorator_list))
        self.class_stack.append(None)
        for stmt in node.body:
            self.visit(stmt)
        self.class_stack.pop()
        self.scopes.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node: ast.Lambda):
        self.visit(node.args)
        a = node.args
        params = a.posonlyargs + a.args + a.kwonlyargs + [x for x in (a.vararg, a.kwarg) if x]
        self.scopes.append({p.arg: UNTYPED for p in params})
        self.visit(node.body)
        self.scopes.pop()

    def visit_If(self, node: ast.If):
        self.visit(node.test)
        narrowed = self.isinstance_narrowing(node.test, node.body)
        if narrowed:
            self.scopes.append(narrowed)
        for stmt in node.body:
            self.visit(stmt)
        if narrowed:
            self.scopes.pop()
        for stmt in node.orelse:
            self.visit(stmt)

    def isinstance_narrowing(self, test: ast.expr, body: list) -> dict:
        """Names that `if isinstance(x, C):` (possibly inside an `and`) makes a C in the body."""
        tests = test.values if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And) else [test]
        assigned = {n.id for stmt in body for n in walk_scope([stmt])
                    if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load)}
        narrowed = {}
        for t in tests:
            if not (isinstance(t, ast.Call) and isinstance(t.func, ast.Name) and t.func.id == "isinstance"
                    and len(t.args) == 2 and not t.keywords and isinstance(t.args[0], ast.Name)):
                continue
            name = t.args[0].id
            if name in assigned or self.lookup_name("isinstance") is not isinstance:
                continue
            self.quiet += 1
            try:
                cls = self.resolve(t.args[1])
            finally:
                self.quiet -= 1
            if inspect.isclass(cls):
                narrowed[name] = Instance(cls, exact=False, declared=True)
        return narrowed

    def visit_Attribute(self, node: ast.Attribute):
        if isinstance(node.ctx, ast.Load):
            self.resolve(node)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call):
        func = self.resolve(node.func)
        if type(func) is BoundMethod:
            self.check_call(node, func.func, drop_first=func.drop_first)
        elif func is not None and type(func) not in (LocalClass, Instance) and callable(func):
            self.check_call(node, func)
        self.generic_visit(node)

    def check_call(self, node: ast.Call, func, drop_first: bool = False):
        if is_placeholder(func):
            return
        try:
            sig = inspect.signature(func)
        except Exception:
            return
        params = list(sig.parameters.values())
        if inspect.isclass(func):
            # Compiled classes can report their __init__'s signature, self included: tokenizers'
            # `decoders.ByteLevel` says `(self)` and takes keywords. Not one we can trust.
            if params and params[0].name == "self":
                return
            # pydantic builds the signature from the fields, but a model's own `__init__(**data)`
            # may take more: llama-index's Document(text=...) maps text to text_resource.
            if getattr(func, "__signature__", None) is not None and accepts_any_keyword(func):
                params.append(inspect.Parameter("kwargs", inspect.Parameter.VAR_KEYWORD))
        if drop_first:
            if params and params[0].kind in (inspect.Parameter.POSITIONAL_ONLY,
                                             inspect.Parameter.POSITIONAL_OR_KEYWORD):
                params = params[1:]
            elif not params or params[0].kind is not inspect.Parameter.VAR_POSITIONAL:
                return
        kinds = {p.kind for p in params}
        name = ast.unparse(node.func)
        module = owner_module(func)
        where = self.env.label(module)

        if inspect.Parameter.VAR_KEYWORD not in kinds:
            accepted = [p.name for p in params
                        if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)]
            for kw in node.keywords:
                if kw.arg and kw.arg not in accepted:
                    self.report(kw, "error", "API003",
                                f"{name}() has no parameter '{kw.arg}' in {where}.{suggest(kw.arg, accepted)}",
                                module)

        has_star = any(isinstance(a, ast.Starred) for a in node.args)
        if inspect.Parameter.VAR_POSITIONAL not in kinds and not has_star:
            max_positional = sum(p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD) for p in params)
            if (inspect.isbuiltin(func) and module.split(".")[0] not in sys.stdlib_module_names | {"builtins"}):
                # A third-party C function's hand-written text signature can be stricter than its
                # parser: numpy 2.5 says `arange(start, /, stop, step, *, dtype)` but takes dtype
                # positionally. (The stdlib's come from Argument Clinic and are exact.)
                max_positional = sum(p.kind is not p.VAR_KEYWORD for p in params)
            if len(node.args) > max_positional:
                self.report(node, "error", "API004",
                            f"{name}() takes at most {max_positional} positional argument(s) "
                            f"in {where}, got {len(node.args)}", module)


def local_names(paths: list[Path]) -> set[str]:
    """Top-level modules/packages that belong to the project itself, so we don't import them."""
    names = set()
    for path in paths:
        base = path if path.is_dir() else path.parent
        for directory in {base.resolve(), Path.cwd().resolve()}:
            if (directory / "__init__.py").exists():
                names.add(directory.name)
            for child in directory.iterdir():
                if child.suffix == ".py":
                    names.add(child.stem)
                elif child.is_dir() and (child / "__init__.py").exists():
                    names.add(child.name)
    return names


def iter_python_files(paths: list[Path]):
    skip = {".venv", "venv", ".git", "__pycache__", "node_modules", ".tox", "build", "dist"}
    for path in paths:
        if path.is_file():
            yield path
        else:
            for file in sorted(path.rglob("*.py")):
                if not skip.intersection(file.parts):
                    yield file


def check_file(env: Environment, file: Path, local: set[str], display: str | None = None) -> list[Finding]:
    display = display or str(file)
    try:
        with tokenize.open(file) as f:  # honours a PEP 263 coding cookie, as Python does
            source = f.read()
    except (SyntaxError, UnicodeDecodeError) as exc:
        return [Finding(display, 1, 1, "error", "API000", f"could not read: {exc}")]
    try:
        return FileChecker(env, display, source, local).run()
    except SyntaxError as exc:
        return [Finding(display, exc.lineno or 1, exc.offset or 1, "error", "API000",
                        f"could not parse: {exc.msg}")]
    except Exception as exc:  # introspecting arbitrary packages; one odd file mustn't sink the run
        return [Finding(display, 1, 1, "error", "API000", f"pipbreak failed on this file: {exc!r}")]


def check_paths(paths: list[Path], extra_local: set[str] = frozenset()) -> tuple[list[Finding], int]:
    env = Environment()
    local = local_names(paths) | set(extra_local)
    findings: list[Finding] = []
    count = 0
    for file in iter_python_files(paths):
        count += 1
        findings.extend(check_file(env, file, local))
    return findings, count


# -- installed packages: do they still agree with each other? ----------------------------------

def installed_distributions() -> dict[str, tuple[importlib.metadata.Distribution, set[str]]]:
    """Each installed distribution (first on sys.path wins, as for imports) and its top-level modules."""
    tops: dict[str, set[str]] = defaultdict(set)
    for top, dists in packages_distributions().items():
        for dist in dists:
            tops[canonical(dist)].add(top)
    found = {}
    for dist in importlib.metadata.distributions():
        name = canonical(dist.metadata["Name"] or "")
        if name and name not in found:
            found[name] = (dist, tops.get(name, set()))
    return found


VENDORED = {"_vendor", "vendor", "_vendored", "vendored", "extern", "_extern"}


def own_packages(dist, tops: set[str], modules: dict[str, list[str]]) -> set[str]:
    """The modules that are this distribution's own code, so it isn't checked against itself.

    Usually its top-level names; but a top-level namespace shared with other distributions
    (`zope`) is narrowed to the shortest paths only this one provides (`zope.interface`).
    """
    name = dist.metadata["Name"]
    own = {top for top in tops if len(modules.get(top, [])) <= 1}
    for path in dist.files or ():
        if path.suffix != ".py" or path.parts[0] not in tops - own:
            continue
        parts = path.parts[:-1] if path.stem == "__init__" else (*path.parts[:-1], path.stem)
        for i in range(2, len(parts) + 1):
            if modules.get(".".join(parts[:i])) == [name]:
                own.add(".".join(parts[:i]))
                break
    return own


def canonical(name: str) -> str:
    return name.lower().replace("-", "_").replace(".", "_")


def check_installed(uses: set[str] = frozenset(), progress=None) -> tuple[list[Finding], int]:
    """Check every installed package's code against the *other* installed packages.

    pip only checks declared version ranges, and those are often open-ended (Flask 2.2 asks for
    Werkzeug>=2.2.2), so a set of packages can install cleanly and still not work together. Only
    calls into another distribution count - a package's own internals and the stdlib are its
    maintainers' business - and missing optional dependencies are ignored. With `uses`, only
    packages that import one of those modules are checked. `progress(done, total, package)` is
    called before each package.
    """
    env = Environment()
    dists = installed_distributions()
    modules = module_distributions()
    owns = {name: own_packages(dist, tops, modules) for name, (dist, tops) in dists.items()}
    # Accept distribution names too: --uses Werkzeug means the `werkzeug` module. A dotted module
    # name (nsp.one) is a module even when it normalizes to a distribution's name (nsp-one).
    uses = {m for u in uses for m in (owns[canonical(u)] if canonical(u) in dists and "." not in u else {u})}
    imports = re.compile(r"^\s*(?:import|from)\s+(" + "|".join(map(re.escape, sorted(uses))) + r")\b", re.M)
    findings: list[Finding] = []
    count = 0
    for done, (name, (dist, tops)) in enumerate(sorted(dists.items())):
        own = owns[name]
        if name == "pipbreak" or uses & own:
            continue
        if progress:
            progress(done, len(dists), f"{dist.metadata['Name']} {dist.version}")
        roots = tops | {f"{t}.py" for t in tops}
        # Vendored copies (setuptools/_vendor/wheel) import themselves by their original names
        # through sys.path tricks, so they'd be checked against the separately installed package.
        # A package's own test suite doesn't run in your application, and is full of platform and
        # version skips we can't see (np.float96 exists only on some platforms).
        files = [(f.as_posix(), Path(dist.locate_file(f))) for f in dist.files or ()
                 if f.suffix == ".py" and f.parts[0] in roots and not VENDORED.intersection(f.parts)
                 and not {"tests", "test"}.intersection(f.parts) and not f.name.startswith("test_")]
        files = [(display, path) for display, path in files if path.is_file()]
        if uses and not any(imports.search(path.read_text(encoding="utf-8", errors="replace"))
                            for _, path in files):
            continue
        label = f"{dist.metadata['Name']}=={dist.version}"
        for display, path in files:
            count += 1
            file_findings = check_file(env, path, own, display)
            # pysaml2's s2repoze plugins start with `from repoze.who... import`, an optional extra:
            # where it isn't installed the module can't be imported, so nothing else in it matters.
            if any(f.code == "API001" and f.col == 1 and "is not installed" in f.message for f in file_findings):
                continue
            for f in file_findings:
                target = distribution_of(modules, f.target) if f.target else None
                if target and canonical(target) != name:
                    findings.append(replace(f, message=f"{label}: {f.message}"))
    return findings, count


def check_source(source: str, path: str = "<string>", local: set[str] = frozenset()) -> list[Finding]:
    return FileChecker(Environment(), path, source, set(local)).run()
