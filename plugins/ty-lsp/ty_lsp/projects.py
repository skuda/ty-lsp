import os
import tomllib

MAX_DEPTH = 3
MAX_DIRS = 20000
SKIP_DIRS = {'node_modules', '__pycache__', 'site-packages'}


def has_ty_config(directory: str) -> bool:
    ty_toml = os.path.join(directory, 'ty.toml')
    try:
        if os.path.isfile(ty_toml):
            with open(ty_toml, 'rb') as f:
                tomllib.load(f)
            return True
        with open(os.path.join(directory, 'pyproject.toml'), 'rb') as f:
            tool = tomllib.load(f).get('tool')
        return isinstance(tool, dict) and 'ty' in tool
    except (OSError, tomllib.TOMLDecodeError):
        return False


def nested_projects(root: str, max_depth: int = MAX_DEPTH, max_dirs: int = MAX_DIRS) -> list[str]:
    """Directories below root (not root itself) with a ty configuration, breadth first, sorted per level."""
    found: list[str] = []
    level, seen = [root], 0
    for _ in range(max_depth):
        nxt: list[str] = []
        for d in level:
            try:
                entries = sorted(os.scandir(d), key=lambda e: e.name)
            except OSError:
                continue
            for e in entries:
                if e.name.startswith('.') or e.name in SKIP_DIRS or not e.is_dir(follow_symlinks=False):
                    continue
                seen += 1
                if seen > max_dirs:
                    return found
                if has_ty_config(e.path):
                    found.append(e.path)
                nxt.append(e.path)
        level = nxt
    return found


def project_folders(root: str) -> list[str]:
    """The ty workspace folders for a workspace root: the root itself when it is a ty project, else
    the ty projects below it, else the root unchanged."""
    if has_ty_config(root):
        return [root]
    return nested_projects(root) or [root]


def project_for_file(path: str) -> str | None:
    """The nearest ancestor directory of path with a ty configuration, or None."""
    d = os.path.dirname(os.path.abspath(path))
    while True:
        if has_ty_config(d):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent
