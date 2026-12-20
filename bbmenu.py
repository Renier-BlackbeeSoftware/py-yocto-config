#!/usr/bin/env python3
"""
bbmenu - a menuconfig-style package selector for Yocto / BitBake builds.

SAFETY MODEL
  * It never writes to your build tree, layers or conf/. It only READS
    conf/local.conf (to pick up a previously pasted bbmenu block).
  * Your package changes can be kept in ONE small json file, changes.json in the
    directory you start bbmenu from (--changes FILE, --no-changes to ignore it). It is
    only written when you choose `f` (save + quit) in the quit prompt or press `w`, and never in
    --image-recipe / --new-image mode.
  * Your selections are printed as a block when you quit (and on `s`);
    you paste it into conf/local.conf yourself.
  * The only files it writes are metadata caches under ~/.cache/bbmenu/
    (disable with --no-cache): a "shared" one per build dir (recipe providers,
    SUMMARY/DESCRIPTION) and an "image" one per build dir + image recipe
    (dependencies, image defaults). See --refresh / --refresh-all. Reading metadata through BitBake's tinfoil
    does touch the normal bitbake cache/ and server files, like any
    bitbake command would.
  * If full metadata discovery fails, it falls back to a READ-ONLY browser;
    selecting packages is disabled rather than guessed.

Needs the `textual` package for the UI (pip install textual, ideally in a venv);
bbmenu_tui.py must sit next to this file.

Run from a shell where you already sourced your oe-init-build-env / `source-bb`:
    python3 bbmenu.py --image <image-recipe>
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

VAR = "IMAGE_INSTALL"
BEGIN = "# >>> bbmenu block >>>"
END = "# <<< bbmenu block <<<"
PKG_RE = re.compile(r"^[A-Za-z0-9_.+\-]+$")
NOISE_PKG = re.compile(r"-(dbg|dev|doc|src|staticdev|ptest|lic)$|-locale(-[\w@.]+)?$")
HIDDEN_KINDS = {"native", "sdk", "cross", "image"}
SKIP_DIRS = {
    ".git",
    "files",
    "__pycache__",
    "node_modules",
    "tmp",
    "tmp-musl",
    "downloads",
    "sstate-cache",
}
STAMP_EXT = (".bb", ".bbappend", ".bbclass", ".inc", ".conf")
UNKNOWN_RECIPE = "(not in metadata)"

# --------------------------------------------------------------------------
# Runs inside bitbake's python (tinfoil). Read-only: dumps raw JSON.
# --------------------------------------------------------------------------
HELPER = r"""
import sys, os, json, re
bbroot, image, out = sys.argv[1:4]
sys.path.insert(0, os.path.join(bbroot, "lib"))
import bb, bb.tinfoil

NAME = re.compile(r"^[A-Za-z0-9_.+\-]+$")
def L(v):
    if v is None:
        return []
    if isinstance(v, str):
        v = v.split()
    try:
        return [str(x) for x in v if NAME.match(str(x))]
    except TypeError:
        return []

layer_cache = {}
def layer_of(fn):
    d = os.path.dirname(fn); seen = []; res = ""
    while d and d != "/":
        if d in layer_cache:
            res = layer_cache[d]; break
        if os.path.isfile(os.path.join(d, "conf", "layer.conf")):
            res = os.path.basename(d); layer_cache[d] = res; break
        seen.append(d); d = os.path.dirname(d)
    for s in seen:
        layer_cache[s] = res
    return res

data = {"recipes": {}, "image": image, "baseline_error": "", "machine": "", "distro": "",
        "layers": [], "bb_version": str(getattr(bb, "__version__", "")),
        "image_install": [], "package_install": [], "image_summary": ""}
with bb.tinfoil.Tinfoil() as t:
    t.prepare(config_only=False)
    cd = t.config_data
    data["machine"] = cd.getVar("MACHINE") or ""
    data["distro"] = cd.getVar("DISTRO") or ""
    data["layers"] = (cd.getVar("BBLAYERS") or "").split()
    rc = t.cooker.recipecaches[""]
    pkgs_of = {}
    for pkg, fns in rc.packages.items():
        for fn in fns:
            pkgs_of.setdefault(fn, []).append(pkg)
    for pn, fns in rc.pkg_pn.items():
        fn = None
        try:
            best = t.find_best_provider(pn)
            fn = next((x for x in reversed(best) if isinstance(x, str) and os.sep in x), None)
        except Exception:
            pass
        if not fn:
            fn = fns[0]
        pk = sorted(set(pkgs_of.get(fn, [])) or [pn], key=lambda p: (p != pn, p))
        try:
            pv = str(rc.pkg_pepvpr[fn][1])
        except Exception:
            pv = ""
        data["recipes"][pn] = {
            "pv": pv, "fn": fn, "layer": layer_of(fn),
            "depends": L(rc.deps.get(fn)),
            "packages": pk,
            "rdepends": {p: L(v) for p, v in (rc.rundeps.get(fn) or {}).items()},
            "inherits": " ".join(str(x) for x in (rc.inherits.get(fn) or [])),
        }
    if image:
        try:
            d = t.parse_recipe(image)
            data["image_install"] = (d.getVar("IMAGE_INSTALL") or "").split()
            data["package_install"] = (d.getVar("PACKAGE_INSTALL") or "").split()
            data["image_summary"] = (d.getVar("SUMMARY") or d.getVar("DESCRIPTION") or "").strip()
        except Exception as e:
            data["baseline_error"] = str(e)

with open(out, "w") as f:
    json.dump(data, f)
print("bbmenu: collected %d recipes (image %s)" % (len(data["recipes"]), image or "-"))
"""

# --------------------------------------------------------------------------
# --pre-fetch-package-info: SUMMARY + DESCRIPTION for many recipes in ONE tinfoil
# session (one server start-up instead of one bitbake-getvar per recipe). Read-only.
# --------------------------------------------------------------------------
INFO_HELPER = r"""
import sys, os, json
bbroot, inp, out = sys.argv[1:4]
sys.path.insert(0, os.path.join(bbroot, "lib"))
import bb, bb.tinfoil

with open(inp) as f:
    items = json.load(f)
res, failed = {}, 0
with bb.tinfoil.Tinfoil() as t:
    t.prepare(config_only=False)
    total = len(items)
    for i, (pn, fn) in enumerate(items, 1):
        try:
            d = t.parse_recipe_file(fn)
            res[pn] = [
                " ".join((d.getVar("SUMMARY") or "").split()),
                " ".join((d.getVar("DESCRIPTION") or "").split()),
            ]
        except Exception:
            failed += 1  # left out on purpose: 'i' can still fetch it lazily later
        if i % 20 == 0 or i == total:
            sys.stderr.write("\rbbmenu: package info %d/%d" % (i, total))
            sys.stderr.flush()
    sys.stderr.write("\n")
with open(out, "w") as f:
    json.dump(res, f)
if failed:
    print("bbmenu: %d recipe(s) could not be parsed for SUMMARY/DESCRIPTION" % failed)
"""


# --------------------------------------------------------------------------
# changes.json:  {"images": {"<image>": {"remove": [...], "add": [...]}}}
# The only file bbmenu ever writes besides its cache, and only when asked (`w`).
# --------------------------------------------------------------------------
CHANGES_NAME = "changes.json"


def _read_changes_doc(path):
    """-> (doc, error). A missing file is an empty document; unreadable/invalid -> (None, why)."""
    if not os.path.isfile(path):
        return {"images": {}}, ""
    try:
        with open(path) as f:
            doc = json.load(f)
    except (OSError, ValueError) as e:
        return None, "cannot read %s: %s" % (path, e)
    if not isinstance(doc, dict):
        return None, "%s: top level must be a json object" % path
    if doc.get("images") is None:
        doc["images"] = {}
    if not isinstance(doc["images"], dict):
        return None, '%s: "images" must be an object' % path
    return doc, ""


def load_changes(path, image):
    """-> (want {pkg: True=add/False=remove}, notes [str], found bool) for one image."""
    doc, err = _read_changes_doc(path)
    if doc is None:
        return {}, [err], False
    if not image:
        return {}, [], False
    entry = doc["images"].get(image)
    if entry is None:
        return {}, [], False
    if not isinstance(entry, dict):
        return {}, ["%s: entry for %r must be an object" % (path, image)], False
    want, notes, clash = {}, [], set()
    for key, val in (("add", True), ("remove", False)):
        items = entry.get(key, [])
        if not isinstance(items, list):
            notes.append('%s: "%s" for %r is not a list, ignored' % (path, key, image))
            continue
        for p in items:
            if not (isinstance(p, str) and PKG_RE.match(p)):
                notes.append("%s: ignored invalid %s entry %r" % (path, key, p))
            elif p in want and want[p] != val:
                clash.add(p)
            else:
                want[p] = val
    for p in sorted(clash):
        want.pop(p, None)
        notes.append("%s: %s is in both add and remove for %r, ignored" % (path, p, image))
    return want, notes, True


def save_changes(path, image, want):
    """Store `want` as the entry for `image`, leaving every other image untouched.
    Returns an error string, or "" on success. Never overwrites a file it cannot parse."""
    if not image:
        return "no --image: changes are stored per image"
    doc, err = _read_changes_doc(path)
    if doc is None:
        return err + " (left untouched)"
    adds = sorted(p for p, v in want.items() if v)
    rems = sorted(p for p, v in want.items() if not v)
    if adds or rems:
        doc["images"][image] = {"remove": rems, "add": adds}
    else:
        doc["images"].pop(image, None)
    try:
        with open(path + ".tmp", "w") as f:
            json.dump(doc, f, indent=2)
            f.write("\n")
        os.replace(path + ".tmp", path)
    except OSError as e:
        return "could not write %s: %s" % (path, e)
    return ""


# --------------------------------------------------------------------------
# block parsing / rendering (pure functions, no file writes)
# --------------------------------------------------------------------------
def block_re():
    return re.compile(re.escape(BEGIN) + r".*?" + re.escape(END) + r"\n?", re.S)


def strip_block(text):
    return block_re().sub("", text)


def read_block(text):
    """Return (want{pkg: True=append/False=remove}, meta{key: value})."""
    m = block_re().search(text)
    want, meta = {}, {}
    if not m:
        return want, meta
    pat = re.compile(
        r"^" + VAR + r'[:_](append|remove)(?:[:_]pn-[^\s=]+)? *= *"\s*(.*?)\s*"\s*$'
    )
    for line in m.group(0).splitlines():
        mm = pat.match(line)
        if mm:
            for p in mm.group(2).split():
                if PKG_RE.match(p):
                    want[p] = mm.group(1) == "append"
        elif line.startswith("# bbmenu:"):
            for tok in line[len("# bbmenu:") :].split():
                if "=" in tok:
                    k, v = tok.split("=", 1)
                    meta[k] = v
    return want, meta


def derive_baseline(queried_image_install, block_want):
    """Undo our own block so the baseline is what the image has WITHOUT bbmenu."""
    base = {p for p in queried_image_install if PKG_RE.match(p)}
    for p, appended in block_want.items():
        if appended:
            base.discard(p)
        else:
            base.add(p)
    return sorted(base)


def render_block(model, args, colon, fp):
    sep = ":" if colon else "_"

    def lhs(op):
        s = "%s%s%s" % (VAR, sep, op)
        if args.scope_image and model.image:
            s += "%spn-%s" % (sep, model.image)
        return s

    adds = sorted(p for p, v in model.want.items() if v)
    rems = sorted(p for p, v in model.want.items() if not v)
    if not adds and not rems:
        return []
    lines = [
        BEGIN,
        "# bbmenu: image=%s machine=%s fp=%s"
        % (model.image or "-", model.machine or "-", fp[:12]),
    ]
    for p in adds:
        lines.append('%s = " %s"' % (lhs("append"), p))
    for p in rems:
        lines.append('%s = "%s"' % (lhs("remove"), p))
    lines.append(END)
    return lines


# --------------------------------------------------------------------------
# environment / cache
# --------------------------------------------------------------------------
def bb_python():
    """Interpreter for the tinfoil helper: the same python3 bitbake itself will pick up from PATH
    (your activated venv). Override with BBMENU_BB_PYTHON."""
    return os.environ.get("BBMENU_BB_PYTHON") or sys.executable


def find_bbroot():
    bb = shutil.which("bitbake")
    if not bb:
        return None
    root = os.path.dirname(os.path.dirname(os.path.realpath(bb)))
    return root if os.path.isdir(os.path.join(root, "lib", "bb")) else None


def bb_version(bbroot):
    try:
        with open(os.path.join(bbroot, "lib", "bb", "__init__.py")) as f:
            m = re.search(r'__version__\s*=\s*"([^"]+)"', f.read())
        return m.group(1) if m else ""
    except OSError:
        return ""


def uses_colon_syntax(ver, mode):
    if mode != "auto":
        return mode == "colon"
    try:
        nums = tuple(int(x) for x in re.findall(r"\d+", ver)[:2])
        return nums >= (1, 52) if nums else True
    except ValueError:
        return True


_stamp_memo = {}


def layer_stamp(path):
    if path in _stamp_memo:
        return _stamp_memo[path]
    n, newest, stack = 0, 0, [path]
    while stack:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        if e.name not in SKIP_DIRS:
                            stack.append(e.path)
                    elif e.name.endswith(STAMP_EXT):
                        n += 1
                        newest = max(
                            newest, int(e.stat(follow_symlinks=False).st_mtime)
                        )
                except OSError:
                    continue
    _stamp_memo[path] = "%d:%d" % (n, newest)
    return _stamp_memo[path]


def compute_fp(args, layers, bbver, with_image=True):
    """Fingerprint of the inputs. with_image=False gives the image-independent one used by
    the shared cache; with_image=True (the original formula) is the per-image one."""
    h = hashlib.sha256()
    if with_image:
        h.update(("image=%s|bb=%s" % (args.image, bbver)).encode())
    else:
        h.update(("shared|bb=%s" % bbver).encode())
    for name in ("bblayers.conf", "local.conf", "site.conf", "auto.conf"):
        p = os.path.join(args.builddir, "conf", name)
        if os.path.isfile(p):
            with open(p, errors="replace") as f:
                txt = f.read()
            h.update((name + strip_block(txt)).encode())
    for l in sorted(layers):
        h.update(("%s=%s" % (l, layer_stamp(l))).encode())
    return h.hexdigest()


def _cache_dir():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(
        os.path.expanduser("~"), ".cache"
    )
    return os.path.join(base, "bbmenu")


def _cache_key(*parts):
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def shared_cache_path(args):
    """Same for every image of this build dir: recipe providers, SUMMARY/DESCRIPTION."""
    return os.path.join(_cache_dir(), "shared-%s.json" % _cache_key(args.builddir))


def image_cache_path(args):
    """Per build dir + image recipe: dependencies and the image's own defaults."""
    return os.path.join(
        _cache_dir(), "image-%s.json" % _cache_key(args.builddir, args.image)
    )


# What lives in which cache. Anything not listed here is not cached.
SHARED_RECIPE_KEYS = ("pv", "fn", "layer", "packages", "inherits")
IMAGE_RECIPE_KEYS = ("depends", "rdepends")
SHARED_TOP_KEYS = ("machine", "distro", "layers", "bb_version", "info")
IMAGE_TOP_KEYS = (
    "image",
    "baseline_error",
    "image_install",
    "package_install",
    "image_summary",
    "baseline",
    "forced",
    "layers",
    "bb_version",
)


def read_json(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def write_json(path, obj, warnings):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w") as f:
            json.dump(obj, f)
        os.replace(path + ".tmp", path)
    except OSError as e:
        warnings.append("Could not write cache (%s); continuing without it." % e)


def save_shared(args, data, warnings):
    out = {k: data[k] for k in SHARED_TOP_KEYS if k in data}
    out["recipes"] = {
        pn: {k: r[k] for k in SHARED_RECIPE_KEYS if k in r}
        for pn, r in data["recipes"].items()
    }
    out["fp"] = data.get("shared_fp", "")
    write_json(shared_cache_path(args), out, warnings)


def save_image(args, data, warnings):
    out = {k: data[k] for k in IMAGE_TOP_KEYS if k in data}
    out["recipes"] = {
        pn: {k: r[k] for k in IMAGE_RECIPE_KEYS if k in r}
        for pn, r in data["recipes"].items()
    }
    out["fp"] = data.get("fp", "")
    write_json(image_cache_path(args), out, warnings)


def merge_caches(shared, image):
    """Rebuild the single data dict the rest of the program expects."""
    data = {k: v for k, v in shared.items() if k not in ("recipes", "fp")}
    data.update({k: v for k, v in image.items() if k not in ("recipes", "fp")})
    data["fp"] = image["fp"]
    data["shared_fp"] = shared["fp"]
    data["recipes"] = {}
    for pn, sr in shared["recipes"].items():
        ir = image["recipes"].get(pn, {})
        r = dict(sr)
        r["depends"] = ir.get("depends", [])
        r["rdepends"] = ir.get("rdepends", {})
        data["recipes"][pn] = r
    return data


def load_valid_cache(path, args, ver, with_image, label):
    d = read_json(path)
    if d is None:
        return None
    fp = compute_fp(
        args, d.get("layers", []), d.get("bb_version", ver), with_image=with_image
    )
    if d.get("fp") == fp:
        return d
    print(
        "bbmenu: cached %s metadata is out of date (layers/config changed), refreshing ..."
        % label
    )
    return None


def fallback_recipes(builddir):
    r = subprocess.run(
        ["bitbake-layers", "show-recipes"], cwd=builddir, capture_output=True, text=True
    )
    recipes, cur = {}, None
    for line in r.stdout.splitlines():
        if not line.strip() or line.startswith(
            ("===", "NOTE", "Parsing", "Summary", "Loading", "Loaded")
        ):
            continue
        if not line[0].isspace() and line.rstrip().endswith(":"):
            cur = line.strip()[:-1]
            recipes[cur] = {
                "pv": "",
                "fn": "",
                "layer": "",
                "depends": [],
                "packages": [cur],
                "rdepends": {},
                "inherits": "",
            }
        elif cur:
            parts = line.split()
            if parts and not recipes[cur]["layer"]:
                recipes[cur]["layer"] = parts[0]
                recipes[cur]["pv"] = parts[1] if len(parts) > 1 else ""
    return {
        "recipes": recipes,
        "baseline": [],
        "forced": [],
        "readonly": True,
        "machine": "",
        "distro": "",
        "image": "",
        "fp": "readonly",
    }


def load_data(args, local_text, warnings):
    data = load_metadata(args, local_text, warnings)
    if getattr(args, "pre_fetch_package_info", False):
        attach_package_info(args, data, warnings)
    return data


def attach_package_info(args, data, warnings):
    """Fill data["info"] = {recipe: [summary, description]} for every recipe not yet cached."""
    if args.data or data.get("readonly"):
        return
    info = data.setdefault("info", {})
    todo = [
        [pn, r["fn"]]
        for pn, r in sorted(data["recipes"].items())
        if r.get("fn") and pn not in info
    ]
    if not todo:
        return
    bbroot = find_bbroot()
    if not bbroot:
        warnings.append("--pre-fetch-package-info skipped: `bitbake` not in PATH.")
        return
    print(
        "bbmenu: pre-fetching SUMMARY/DESCRIPTION for %d recipes through tinfoil "
        "(one-off, cached afterwards) ..." % len(todo)
    )
    fd, inp = tempfile.mkstemp(prefix="bbmenu-info-in-", suffix=".json")
    os.close(fd)
    fd, out = tempfile.mkstemp(prefix="bbmenu-info-out-", suffix=".json")
    os.close(fd)
    try:
        with open(inp, "w") as f:
            json.dump(todo, f)
        rc = subprocess.call(
            [bb_python(), "-c", INFO_HELPER, bbroot, inp, out], cwd=args.builddir
        )
        got = {}
        if rc == 0:
            try:
                with open(out) as f:
                    got = json.load(f)
            except (OSError, ValueError):
                got = {}
    finally:
        for p in (inp, out):
            try:
                os.unlink(p)
            except OSError:
                pass
    if not got:
        warnings.append(
            "--pre-fetch-package-info: could not read package info (rc=%s); "
            "press i to fetch one at a time." % rc
        )
        return
    info.update(got)
    if not args.no_cache:
        save_shared(args, data, warnings)  # info belongs to the shared cache


def load_metadata(args, local_text, warnings):
    if args.data:
        with open(args.data) as f:
            data = json.load(f)
        data.setdefault("fp", "offline")
        return data
    use_cache = not args.no_cache
    sp, ip = shared_cache_path(args), image_cache_path(args)
    bbroot = find_bbroot()
    ver = bb_version(bbroot) if bbroot else ""

    if args.refresh_all and use_cache:
        for p in (sp, ip):
            try:
                os.unlink(p)
            except OSError:
                pass
        print("bbmenu: cleared the shared and image caches")

    shared = load_valid_cache(sp, args, ver, False, "shared") if use_cache else None
    image = None
    if use_cache and shared and not args.refresh:
        image = load_valid_cache(ip, args, ver, True, "image")
        if image and set(image.get("recipes", {})) != set(shared["recipes"]):
            image = None  # the two caches disagree on the recipe set
    if shared and image:
        return merge_caches(shared, image)

    if not bbroot:
        sys.exit(
            "bbmenu: `bitbake` not in PATH. Run your `source-bb` first, then start bbmenu "
            "from that same shell. (Nothing was modified.)"
        )
    print(
        "bbmenu: reading recipe metadata through tinfoil (first run takes a while) ..."
    )
    fd, tmp = tempfile.mkstemp(prefix="bbmenu-", suffix=".json")
    os.close(fd)
    try:
        rc = subprocess.call(
            [bb_python(), "-c", HELPER, bbroot, args.image, tmp], cwd=args.builddir
        )
        raw = None
        if rc == 0:
            try:
                with open(tmp) as f:
                    raw = json.load(f)
            except (OSError, ValueError):
                raw = None
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    if raw is None:
        warnings.append(
            "Metadata discovery via tinfoil failed (rc=%s): READ-ONLY mode, "
            "package selection is disabled." % rc
        )
        return fallback_recipes(args.builddir)
    block_want, _ = read_block(local_text)
    raw["baseline"] = derive_baseline(raw.get("image_install", []), block_want)
    raw["forced"] = sorted(
        p
        for p in set(raw.get("package_install", [])) - set(raw.get("image_install", []))
        if PKG_RE.match(p)
    )
    bbv = raw.get("bb_version", ver)
    raw["fp"] = compute_fp(args, raw.get("layers", []), bbv, with_image=True)
    raw["shared_fp"] = compute_fp(args, raw.get("layers", []), bbv, with_image=False)

    # A still-valid shared cache keeps its SUMMARY/DESCRIPTION: only the image part is redone.
    if shared and set(shared["recipes"]) != set(raw["recipes"]):
        shared = None
    if shared:
        raw["info"] = shared.get("info", {})
    if use_cache:
        if not shared:
            save_shared(args, raw, warnings)
        save_image(args, raw, warnings)
    return raw


def get_var(builddir, pn, var):
    for flags in (["-q"], []):
        try:
            r = subprocess.run(
                ["bitbake-getvar"] + flags + ["-r", pn, "--value", var],
                cwd=builddir,
                capture_output=True,
                text=True,
                timeout=180,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        if r.returncode == 0:
            return " ".join(
                l.strip()
                for l in r.stdout.splitlines()
                if l.strip()
                and not l.startswith(("NOTE", "WARNING", "Loading", "COMMAND"))
                and "bitbake.lock" not in l  # lsof lines printed when the lock is busy
            )
    return ""


# --------------------------------------------------------------------------
# rules (small user-editable json)
# --------------------------------------------------------------------------
def load_rules(path, warnings):
    rules = {
        "hide_recipes": [],
        "hide_packages": [],
        "protected": [],
        "conflicts": [],
        "requires": {},
        "notes": {},
        "presets": {},
    }
    if not path or not os.path.isfile(path):
        return rules
    try:
        with open(path) as f:
            raw = json.load(f)
    except (OSError, ValueError) as e:
        warnings.append("Rules file %s ignored: %s" % (path, e))
        return rules
    for k, v in raw.items():
        if k.startswith("_"):
            continue
        if k not in rules:
            warnings.append("rules: unknown key %r ignored" % k)
        elif isinstance(rules[k], list) and isinstance(v, list):
            rules[k] = v
        elif isinstance(rules[k], dict) and isinstance(v, dict):
            rules[k] = v
        else:
            warnings.append("rules: %r has the wrong type, ignored" % k)
    for k in ("hide_recipes", "hide_packages"):
        ok = []
        for rx in rules[k]:
            try:
                ok.append(re.compile(rx))
            except (re.error, TypeError):
                warnings.append("rules: bad regex %r in %s" % (rx, k))
        rules[k] = ok
    rules["conflicts"] = [
        c for c in rules["conflicts"] if isinstance(c, list) and len(c) == 2
    ]
    return rules


# --------------------------------------------------------------------------
# model
# --------------------------------------------------------------------------
def class_names(inherits):
    out = set()
    for tok in inherits.split():
        b = os.path.basename(tok)
        out.add(b[:-8] if b.endswith(".bbclass") else b)
    return out


def classify(pn, classes):
    if pn.endswith("-native") or pn.startswith("native-"):
        return "native"
    if pn.startswith("nativesdk-") or "-crosssdk" in pn or "-cross-canadian" in pn:
        return "sdk"
    if re.match(r".+-cross(-|$)", pn) or pn.endswith(("-initial", "-intermediate")):
        return "cross"
    if pn.startswith("packagegroup-") or "packagegroup" in classes:
        return "group"
    if "image" in classes or pn.endswith("-image"):
        return "image"
    return "normal"


class Model:
    def __init__(self, data, block_want, rules):
        self.recipes = data["recipes"]
        self.readonly = bool(data.get("readonly"))
        self.baseline = set(data.get("baseline") or [])
        self.forced = set(data.get("forced") or [])
        self.image = data.get("image", "")
        self.machine = data.get("machine", "")
        self.image_summary = data.get("image_summary", "")
        self.rules = rules
        info = data.get("info") or {}
        self.summary = {pn: v[0] for pn, v in info.items() if len(v) > 1}
        self.description = {pn: v[1] for pn, v in info.items() if len(v) > 1}
        self.rev_rt, self.rev_build, self.pkg2recipe = {}, {}, {}
        for pn, r in self.recipes.items():
            r["classes"] = class_names(r.get("inherits", ""))
            r["kind"] = classify(pn, r["classes"])
            r["main"] = pn if pn in r["packages"] else None
            for p in r["packages"]:
                self.pkg2recipe.setdefault(p, pn)
            for dep in r["depends"]:
                self.rev_build.setdefault(dep, set()).add(pn)
            for p, deps in r["rdepends"].items():
                for d in deps:
                    self.rev_rt.setdefault(d, set()).add(p)
        unknown = sorted(
            p for p in block_want if p not in self.pkg2recipe and p not in self.baseline
        )
        if unknown:
            self.recipes[UNKNOWN_RECIPE] = {
                "pv": "",
                "fn": "",
                "layer": "?",
                "depends": [],
                "packages": unknown,
                "rdepends": {},
                "inherits": "",
                "classes": set(),
                "kind": "normal",
                "main": None,
            }
            for p in unknown:
                self.pkg2recipe[p] = UNKNOWN_RECIPE
        self.unknown = unknown
        self.names = sorted(self.recipes)
        self.want = {}
        self._closure = None
        for p, v in block_want.items():
            self.set_state(p, v)
        self.noop_in_block = [p for p in block_want if p not in self.want]

    def normalize(self, want):
        """Drop entries that equal the image default (what set_state would drop)."""
        return {p: v for p, v in want.items() if v != (p in self.baseline)}

    # state --------------------------------------------------------------
    def eff(self, pkg):
        return self.want.get(pkg, pkg in self.baseline)

    def set_state(self, pkg, val):
        if val == (pkg in self.baseline):
            self.want.pop(pkg, None)
        else:
            self.want[pkg] = val
        self._closure = None

    def selected(self):
        s = set(self.baseline)
        for p, v in self.want.items():
            (s.add if v else s.discard)(p)
        return s

    def closure(self):
        """Advisory: everything reachable through declared RDEPENDS from selected+forced."""
        if self._closure is None:
            seen, stack = set(), list(self.selected() | self.forced)
            while stack:
                p = stack.pop()
                if p in seen:
                    continue
                seen.add(p)
                pn = self.pkg2recipe.get(p)
                if pn:
                    stack.extend(self.recipes[pn]["rdepends"].get(p, []))
            self._closure = seen
        return self._closure

    def requirers_installed(self, pkg):
        cl = self.closure()
        sel = self.selected() | self.forced
        return sorted(
            p
            for p in self.rev_rt.get(pkg, ())
            if p in cl and p != pkg and (p in sel or p in cl)
        )

    def marker(self, pkg):
        if pkg in self.want:
            return "[+]" if self.want[pkg] else "[-]"
        if pkg in self.baseline:
            return "[*]"
        if pkg in self.forced:
            return "[!]"
        if pkg in self.closure():
            return "[D]"
        return "[ ]"

    # visibility ---------------------------------------------------------
    def pkg_hidden(self, p):
        if p in self.want or p in self.baseline:
            return False
        return bool(NOISE_PKG.search(p)) or any(
            r.search(p) for r in self.rules["hide_packages"]
        )

    def recipe_hidden(self, pn):
        r = self.recipes[pn]
        if any(p in self.want for p in r["packages"]):
            return False
        return r["kind"] in HIDDEN_KINDS or any(
            rx.search(pn) for rx in self.rules["hide_recipes"]
        )

    def visible_pkgs(self, pn, show_all):
        return [
            p
            for p in self.recipes[pn]["packages"]
            if show_all or not self.pkg_hidden(p)
        ]


def commands_for(pn, rec, layer):
    kernel_like = bool(rec.get("classes", set()) & {"cml1", "kernel"})
    out = [
        "# --- %s ---" % pn,
        "# patch the source with devtool (commit inside the workspace tree):",
        "devtool modify %s" % pn,
        "cd workspace/sources/%s    # edit, then: git add -A && git commit" % pn,
        "devtool finish %s %s    # commits become patches + a bbappend in your layer"
        % (pn, layer),
        "devtool reset %s    # ...or abandon the workspace" % pn,
        "# edit the recipe itself:",
        "devtool edit-recipe %s" % pn,
        "# replace one file the package installs, without devtool modify:",
        "recipetool newappend %s %s" % (layer, pn),
        "recipetool appendfile %s /path/on/device /path/to/your/edited/file    # see: recipetool appendfile --help"
        % layer,
        "# see what already overrides it:",
        "bitbake-layers show-appends %s" % pn,
    ]
    if kernel_like:
        out += [
            "# this recipe has a Kconfig (real menuconfig):",
            "bitbake -c menuconfig %s" % pn,
            "bitbake -c diffconfig %s    # prints a config fragment to keep in your layer"
            % pn,
        ]
    out += [
        "bitbake -c devshell %s" % pn,
        "bitbake -c cleansstate %s    # DESTRUCTIVE-ish: drops this recipe's sstate, forces a rebuild"
        % pn,
    ]
    return out


# --------------------------------------------------------------------------
def output_text(model, args, colon, fp, initial):
    if model.readonly:
        return ["Read-only mode: nothing to output."]
    block = render_block(model, args, colon, fp)
    out = []
    if not block:
        out.append("# No changes relative to the image defaults.")
        out.append("# If conf/local.conf still contains a bbmenu block, delete it.")
    else:
        out += block
    notes = []
    for p, v in sorted(model.want.items()):
        if not v:
            reqs = model.requirers_installed(p)
            if reqs:
                notes.append(
                    "# note: %s is removed from IMAGE_INSTALL but still needed by: %s"
                    % (p, ", ".join(reqs[:6]))
                )
    if notes:
        out += ["", "# (advisory, not part of the block; do not paste)"] + notes
    return out


def layer_root_of(fn):
    """Directory of the layer (the one holding conf/layer.conf) that contains recipe file fn."""
    d = os.path.dirname(fn or "")
    while d and d != os.sep:
        if os.path.isfile(os.path.join(d, "conf", "layer.conf")):
            return d
        d = os.path.dirname(d)
    return ""


def image_recipe_steps(model, args, colon):
    """Steps to turn the current selection into your own image recipe that builds on --image."""
    if model.readonly:
        return ["Read-only mode: nothing to output."]
    base = model.image
    if not base:
        return ["No --image was loaded, so there is no base image to build on."]
    name = getattr(args, "new_image", None) or base + "-custom"
    sep = ":" if colon else "_"
    layer = args.layer.rstrip("/")
    rdir = layer + "/recipes-core/images"
    rfile = "%s/%s.bb" % (rdir, name)

    # `require` path is relative to a layer root (found through BBPATH)
    fn = (model.recipes.get(base) or {}).get("fn", "")
    root = layer_root_of(fn)
    if fn and root:
        req = os.path.relpath(fn, root)
        req_note = None
    else:
        req = "recipes-core/images/%s.bb" % base
        req_note = "# CHECK this path: relative to the layer root that holds %s.bb\n" % base \
                   + "#   find it with: bitbake-getvar -r %s --value FILE" % base

    adds = sorted(p for p, v in model.want.items() if v)
    rems = sorted(p for p, v in model.want.items() if not v)

    body = ["SUMMARY = \"%s (based on %s)\"" % (name, base),
            "",
            "# everything from the base image: IMAGE_INSTALL, IMAGE_FEATURES, IMAGE_FSTYPES, ...",
            "require %s" % req,
            ""]
    if adds:
        body.append("IMAGE_INSTALL%sappend = \" %s\"" % (sep, " ".join(adds)))
    if rems:
        body.append("IMAGE_INSTALL%sremove = \"%s\"" % (sep, " ".join(rems)))
    if not adds and not rems:
        body.append("# no package changes selected in bbmenu; add IMAGE_INSTALL%sappend / %sremove here" % (sep, sep))
    body += ["",
             "# other image knobs go here too, for example:",
             "# IMAGE_FEATURES%sappend = \" ssh-server-dropbear\"" % sep,
             "# IMAGE_FSTYPES%sappend = \" tar.gz\"" % sep]

    out = ["# Make your own image '%s' based on '%s'" % (name, base),
           "# (run from the directory you normally run bitbake from, build env sourced; nothing here was executed)",
           "",
           "# 1. create the recipe in your layer",
           "mkdir -p %s" % rdir,
           "cat > %s <<'EOF'" % rfile]
    out += body
    out.append("EOF")
    if req_note:
        out += ["", req_note]
    out += ["",
            "# 2. make sure that layer is part of the build (skip if show-layers lists it)",
            "bitbake-layers show-layers | grep %s" % os.path.basename(layer),
            "# bitbake-layers add-layer %s" % layer,
            "",
            "# 3. delete the bbmenu block from conf/local.conf if you pasted one:",
            "#    it changes IMAGE_INSTALL for every image and would apply on top of this recipe",
            "",
            "# 4. verify it is found and see the final package list",
            "bitbake-layers show-recipes %s" % name,
            "bitbake-getvar -r %s --value IMAGE_INSTALL" % name,
            "bitbake-getvar -r %s --value PACKAGE_INSTALL" % name,
            "",
            "# 5. build",
            "bitbake %s" % name,
            "",
            "# 6. result",
            "ls tmp/deploy/images/%s/ | grep %s" % (model.machine or "<machine>", name),
            "cat tmp/deploy/images/%s/%s-%s.manifest   # exact packages in the image"
            % (model.machine or "<machine>", name, model.machine or "<machine>")]

    notes = []
    for p in rems:
        if p in model.forced:
            notes.append("# note: %s is installed by image features/bootstrap, :remove will not drop it" % p)
        else:
            reqs = model.requirers_installed(p)
            if reqs:
                notes.append("# note: %s is removed but still needed by: %s" % (p, ", ".join(reqs[:6])))
    if notes:
        out += ["", "# (advisory)"] + notes
    return out


def main():
    ap = argparse.ArgumentParser(
        description="menuconfig-style package selector for Yocto builds (read-only, prints local.conf block)"
    )
    ap.add_argument(
        "--builddir",
        default=os.environ.get("BUILDDIR") or os.getcwd(),
        help="build dir containing conf/local.conf (default: $BUILDDIR or cwd)",
    )
    ap.add_argument(
        "--image",
        default=os.environ.get("BBMENU_IMAGE", "fwimage"),
        help="image recipe whose package list is the baseline",
    )
    ap.add_argument(
        "--scope-image",
        action="store_true",
        help="scope lines to the image (IMAGE_INSTALL:append:pn-<image>)",
    )
    ap.add_argument(
        "--syntax",
        choices=("auto", "colon", "legacy"),
        default="auto",
        help="override syntax: colon (:append) or legacy (_append); auto detects from bitbake version",
    )
    ap.add_argument(
        "--layer", default="layers/meta-blackbee", help="layer used in printed commands"
    )
    ap.add_argument(
        "--pre-fetch-package-info",
        action="store_true",
        help="before starting, read SUMMARY and DESCRIPTION of every recipe (one tinfoil "
        "session, slow the first time, cached afterwards) so the detail panel and search "
        "have them without pressing i (off by default)",
    )
    ap.add_argument(
        "--image-recipe",
        action="store_true",
        help="enable the 'make your own image recipe' feature: key r in the TUI, and the "
        "steps are printed on exit (off by default)",
    )
    ap.add_argument(
        "--new-image",
        default=None,
        metavar="NAME",
        help="name of your own image recipe (default: <image>-custom); implies --image-recipe",
    )
    ap.add_argument(
        "--rules",
        default=None,
        help="rules json (default: bbmenu-rules.json next to this script)",
    )
    ap.add_argument(
        "--refresh",
        action="store_true",
        help="rebuild only the image cache (this build dir + --image: dependencies, image "
        "defaults); the shared cache with SUMMARY/DESCRIPTION is kept",
    )
    ap.add_argument(
        "--refresh-all",
        action="store_true",
        help="clear both caches (shared and image) and rebuild everything",
    )
    ap.add_argument(
        "--no-cache", action="store_true", help="never read or write the metadata caches"
    )
    ap.add_argument(
        "--changes",
        default=None,
        metavar="FILE",
        help="json file that stores your changes per image (default: %s in the directory "
        "you start bbmenu from)" % CHANGES_NAME,
    )
    ap.add_argument(
        "--no-changes",
        action="store_true",
        help="do not read or write the changes file (start clean, nothing is stored)",
    )
    ap.add_argument(
        "--data",
        help="load a metadata json dump instead of asking bitbake (offline/testing)",
    )
    args = ap.parse_args()
    args.image_recipe = args.image_recipe or bool(args.new_image)

    args.changes = os.path.abspath(args.changes or os.path.join(os.getcwd(), CHANGES_NAME))
    args.builddir = os.path.abspath(args.builddir)
    conf = os.path.join(args.builddir, "conf", "local.conf")
    if not os.path.isfile(conf):
        sys.exit("bbmenu: %s not found (use --builddir)" % conf)
    with open(conf, errors="replace") as f:
        local_text = f.read()
    warnings = []
    rules_path = args.rules or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "bbmenu-rules.json"
    )
    rules = load_rules(rules_path, warnings)

    data = load_data(args, local_text, warnings)
    block_want, meta = read_block(local_text)
    # changes.json: saved add/remove for this image, applied on top of the local.conf block
    if args.no_changes:
        read_off, write_off = "switched off (--no-changes)", "switched off (--no-changes)"
    elif not args.image:
        read_off = write_off = "needs --image (changes are stored per image)"
    else:
        read_off = ""
        write_off = (
            "not written in --image-recipe / --new-image mode" if args.image_recipe else ""
        )
    want, saved_changes = dict(block_want), {}
    if not read_off:
        saved_changes, notes, _ = load_changes(args.changes, args.image)
        warnings.extend(notes)
        clash = sorted(
            p for p in saved_changes if p in block_want and block_want[p] != saved_changes[p]
        )
        if clash:
            warnings.append(
                "%s overrides the local.conf block for: %s"
                % (os.path.basename(args.changes), ", ".join(clash[:8]))
            )
        want.update(saved_changes)
        if saved_changes:
            na = sum(1 for v in saved_changes.values() if v)
            print(
                "bbmenu: applied saved changes for %s from %s (add %d, remove %d)"
                % (args.image, args.changes, na, len(saved_changes) - na)
            )
    model = Model(data, want, rules)
    fp = data.get("fp", "")
    bbroot = find_bbroot()
    colon = uses_colon_syntax(
        data.get("bb_version") or (bb_version(bbroot) if bbroot else ""), args.syntax
    )

    if data.get("baseline_error"):
        warnings.append(
            "Could not read defaults from image %r: %s"
            % (args.image, data["baseline_error"])
        )
    if args.image and args.image not in model.recipes:
        warnings.append("--image %r is not a known recipe." % args.image)
    if not args.image:
        imgs = [n for n in model.names if model.recipes[n]["kind"] == "image"]
        warnings.append(
            "No --image: defaults unknown. Image recipes: %s"
            % (", ".join(imgs[:12]) or "none")
        )
    if meta.get("fp") and fp and meta["fp"] != fp[:12]:
        warnings.append(
            "The bbmenu block in local.conf was made for a different configuration "
            "(fp %s != %s). Review it." % (meta["fp"], fp[:12])
        )
    if model.unknown:
        warnings.append(
            "Saved changes / block mention packages not in the metadata: %s"
            % ", ".join(model.unknown[:8])
        )
    if model.noop_in_block:
        warnings.append(
            "Saved changes / block entries that change nothing were dropped: %s"
            % ", ".join(model.noop_in_block[:8])
        )
    for w in warnings:
        print("bbmenu: " + w)

    try:
        import bbmenu_tui
    except ImportError as e:
        sys.exit(
            "bbmenu: cannot start the UI (%s).\n"
            "  python3 -m venv ~/.venvs/bbmenu && ~/.venvs/bbmenu/bin/pip install textual\n"
            "  ~/.venvs/bbmenu/bin/python bbmenu.py ...   (bbmenu_tui.py must be next to bbmenu.py)"
            % e
        )
    import types

    ctx = types.SimpleNamespace(
        model=model,
        args=args,
        fp=fp,
        colon=colon,
        warnings=warnings,
        commands_for=commands_for,
        output_text=output_text,
        image_recipe_steps=image_recipe_steps,
        get_var=get_var,
        load_changes=load_changes,
        save_changes=save_changes,
        changes=types.SimpleNamespace(
            path=args.changes,
            read_off=read_off,
            write_off=write_off,
            saved=model.normalize(saved_changes),
        ),
        PKG_RE=PKG_RE,
        UNKNOWN_RECIPE=UNKNOWN_RECIPE,
        NOISE_PKG=NOISE_PKG,
    )
    app = bbmenu_tui.run_tui(ctx)
    print()
    if model.readonly:
        print("bbmenu: read-only session, nothing to paste.")
        return
    if not write_off and model.want != app.saved:
        print(
            "bbmenu: note: the changes below are NOT stored in %s (press w in the UI to save)."
            % args.changes
        )
    lines = output_text(model, args, colon, fp, app.initial)
    print("=" * 70)
    print(
        "Paste into conf/local.conf (replace any previous bbmenu block). Nothing was written."
    )
    print("=" * 70)
    print("\n".join(lines))
    print("=" * 70)
    if app.marked:
        print("\n# ---- commands for the recipes you marked (run these yourself) ----")
        for pn in app.marked:
            print("\n".join(commands_for(pn, model.recipes[pn], args.layer)))
            print()
    if args.image_recipe:
        print("\n" + "=" * 70)
        print("Steps to make your own image based on %s" % (model.image or "-"))
        print("=" * 70)
        print("\n".join(image_recipe_steps(model, args, colon)))
        print("=" * 70)
    if model.image:
        print("# then verify / build:")
        print("bitbake-getvar -r %s --value %s" % (model.image, VAR))
        print("bitbake %s" % model.image)


if __name__ == "__main__":
    main()
