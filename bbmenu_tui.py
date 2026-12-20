"""bbmenu_tui - Textual front-end for bbmenu.py (writes nothing except changes.json, on `w`).

Requires:  pip install textual
"""

import os
from collections import Counter

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    DataTable,
    Footer,
    Header,
    Input,
    OptionList,
    Static,
    Tab,
    Tabs,
)
from textual.widgets.option_list import Option

MODES = ("All", "Selected", "Changed", "Installed")

# marker code -> (icon, label, rich style)
STATE = {
    "[*]": ("●", "selected", "cyan"),
    "[+]": ("+", "add", "bold green"),
    "[-]": ("−", "remove", "bold red"),
    "[!]": ("!", "feature", "yellow"),
    "[D]": ("↳", "dependency", "dim yellow"),
    "[ ]": (" ", "", ""),
    "---": ("·", "open ▸", "dim"),
}

HELP = """\
MOVE        ↑ ↓  j k  PgUp PgDn  g (top)  G (bottom)  { }  up / down 10 rows
CHANGE      Space  toggle          y  add to image         n  remove from image
            u  reset to default
FIND        /  search (packages, recipes, loaded summaries/descriptions)      Esc  clear
VIEW        v  flat packages <-> recipe tree (Enter expands a recipe)
            h l  previous / next tab (All / Selected / Changed / Installed)
            a  jump to a package that requires this one (the 'Required by' list)
            z  jump to something this one depends on (runtime deps first, then build deps)
            .  show hidden
            f  filter: selected / dependencies / layer (where the recipe comes from)
INSPECT     i or Enter (flat)  fetch SUMMARY + DESCRIPTION (read-only bitbake-getvar)
            J K  scroll the detail panel     ctrl+d ctrl+u  half page (mouse wheel works too)
CHANGES     q  on quit: y quit    n stay    f save to changes.json and quit
            w  save your changes for this image to changes.json now (the only file bbmenu writes)
            o  import (replace your changes with the ones stored for this image)
CUSTOMISE   c  commands to run yourself      m  mark recipe (commands printed on exit)
OTHER       p  presets (rules json)   s  local.conf block   q  quit   ctrl+p  palette

STATES
  ●  selected   in the image's IMAGE_INSTALL
  +  add        you add it          −  remove    you remove it
  !  feature    installed by image features/bootstrap, not removable via IMAGE_INSTALL
  ↳  dependency installed as a dependency (advisory, declared RDEPENDS only)

Removing a package from IMAGE_INSTALL does not guarantee it leaves the image, and
never stops its recipe from building. Nothing is written to disk; the block is
shown with s and printed when you quit.
"""


class TextModal(ModalScreen):
    BINDINGS = [Binding("escape,q", "close", "Close"), Binding("c", "copy", "Copy")]

    def __init__(self, title, text, copyable=True):
        super().__init__()
        self._title, self._text, self._copyable = title, text, copyable

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(self._title, classes="dlg-title")
            with VerticalScroll(classes="dlg-body"):
                yield Static(Text(self._text), classes="dlg-text")
            yield Static(
                "esc close" + ("   c copy to clipboard" if self._copyable else ""),
                classes="dlg-hint",
            )

    def action_close(self):
        self.dismiss(None)

    def action_copy(self):
        if not self._copyable:
            return
        try:
            self.app.copy_to_clipboard(self._text)
            self.notify("Copied to clipboard (terminal must support OSC 52)")
        except Exception:
            self.notify(
                "Clipboard not available; select the text with your mouse instead",
                severity="warning",
            )


class ConfirmModal(ModalScreen[bool]):
    BINDINGS = [Binding("y", "yes", "Yes"), Binding("n,escape", "no", "No")]

    def __init__(self, message):
        super().__init__()
        self._message = message

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog small"):
            yield Static(Text(self._message), classes="dlg-text")
            yield Static("y yes    n / esc no", classes="dlg-hint")

    def action_yes(self):
        self.dismiss(True)

    def action_no(self):
        self.dismiss(False)


class QuitModal(ModalScreen[str]):
    """y quit, n / esc stay, f save to changes.json and quit (f only when saving is possible)."""

    BINDINGS = [
        Binding("y", "answer('quit')", "Quit"),
        Binding("n,escape", "answer('stay')", "Stay"),
        Binding("f", "answer('save')", "Save + quit"),
    ]

    def __init__(self, message, can_save):
        super().__init__()
        self._message, self._can_save = message, can_save

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog small"):
            yield Static(Text(self._message), classes="dlg-text")
            yield Static(
                "y quit    n / esc stay" + ("    f save to file + quit" if self._can_save else ""),
                classes="dlg-hint",
            )

    def action_answer(self, what):
        if what == "save" and not self._can_save:
            return
        self.dismiss(what)


class PickModal(ModalScreen):
    BINDINGS = [Binding("escape,q", "close", "Cancel")]

    def __init__(self, title, items, hint="enter jump    esc cancel"):
        super().__init__()
        self._title, self._items, self._hint = title, items, hint

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog small"):
            yield Static(self._title, classes="dlg-title")
            yield OptionList(*[Option(label, id=oid) for oid, label in self._items])
            yield Static(self._hint, classes="dlg-hint")

    @on(OptionList.OptionSelected)
    def picked(self, event):
        self.dismiss(event.option.id)

    def action_close(self):
        self.dismiss(None)


class PresetModal(ModalScreen):
    BINDINGS = [Binding("escape,q", "close", "Cancel")]

    def __init__(self, presets):
        super().__init__()
        self._presets = presets

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog small"):
            yield Static("Apply a preset", classes="dlg-title")
            yield OptionList(
                *[
                    Option(
                        Text.assemble(
                            (n, "bold"),
                            "  ",
                            (
                                p.get("description", "") if isinstance(p, dict) else "",
                                "dim",
                            ),
                        ),
                        id=n,
                    )
                    for n, p in sorted(self._presets.items())
                ]
            )
            yield Static("enter apply    esc cancel", classes="dlg-hint")

    @on(OptionList.OptionSelected)
    def picked(self, event):
        self.dismiss(event.option.id)

    def action_close(self):
        self.dismiss(None)


class BBMenu(App):
    TITLE = "bbmenu"
    CSS = """
    #controls { height: 3; padding: 0 1; }
    #controls Tabs { width: 1fr; }
    #search { width: 40; }
    #main { height: 1fr; }
    #table { width: 1fr; height: 100%; }
    #detail { width: 60; padding: 0 2; border-left: tall $primary-darken-2; background: $surface; }
    #statusbar { height: 1; background: $boost; padding: 0 1; }
    #msg { width: 1fr; }
    #counts { width: auto; }

    ModalScreen { align: center middle; }
    .dialog { width: 90%; max-width: 110; height: auto; max-height: 85%;
              border: round $primary; background: $surface; padding: 1 2; }
    .dialog.small { width: 70; }
    .dlg-title { text-style: bold; color: $accent; margin-bottom: 1; }
    .dlg-body { height: auto; max-height: 30; }
    .dlg-hint { color: $text-muted; margin-top: 1; }
    """
    BINDINGS = [
        Binding("space", "toggle", "Toggle"),
        Binding("y", "enable", "Add"),
        Binding("n", "disable", "Remove"),
        Binding("u", "reset", "Reset", show=False),
        Binding("slash", "search", "Search"),
        Binding("escape", "clear", "Clear", show=False),
        Binding("v", "view", "Flat/Tree"),
        Binding("h", "tab_left", "Tab ◂"),
        Binding("l", "tab_right", "Tab ▸"),
        Binding("a", "jump_required", "Jump to required"),
        Binding("z", "jump_depends", "Jump to depends"),
        Binding("full_stop", "hidden", "Hidden"),
        Binding("f", "filter", "Filter"),
        Binding("w", "save_changes", "Save"),
        Binding("o", "import_changes", "Import", show=False),
        Binding("i", "info", "Info"),
        Binding("c", "commands", "Cmds"),
        Binding("m", "mark", "Mark", show=False),
        Binding("p", "presets", "Presets", show=False),
        Binding("s", "output", "Output"),
        Binding("r", "image_recipe", "Image recipe"),
        Binding("question_mark", "help", "Help"),
        Binding("q", "quit_app", "Quit"),
        Binding("j", "down", "Down", show=False),
        Binding("k", "up", "Up", show=False),
        Binding("g", "top", "Top", show=False),
        Binding("G", "bottom", "Bottom", show=False),
        Binding("left_curly_bracket", "up10", "Up 10", show=False),
        Binding("right_curly_bracket", "down10", "Down 10", show=False),
        Binding("J", "detail_down", "Detail down", show=False),
        Binding("K", "detail_up", "Detail up", show=False),
        Binding("ctrl+d", "detail_page_down", "Detail page down", show=False),
        Binding("ctrl+u", "detail_page_up", "Detail page up", show=False),
    ]

    def __init__(self, ctx):
        super().__init__()
        self.ctx, self.m, self.opts = ctx, ctx.model, ctx.args
        self.initial = dict(self.m.want)
        self.saved = dict(ctx.changes.saved)  # what changes.json holds for this image
        self.filter = None  # None or (kind, value): ("selected"|"deps", None) / ("layer", name)
        self.flat, self.expanded = True, set()
        self.query_text, self.view_mode, self.show_all = "", 0, False
        self.marked = []
        self._loaded = False
        self._search_timer = None

    # layout -------------------------------------------------------------
    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="controls"):
            yield Tabs(*[Tab(n, id="mode%d" % i) for i, n in enumerate(MODES)])
            yield Input(placeholder="/  search packages, recipes…", id="search")
        with Horizontal(id="main"):
            yield DataTable(id="table", cursor_type="row", zebra_stripes=True)
            with VerticalScroll(id="detail"):
                yield Static(id="detail-text")
        with Horizontal(id="statusbar"):
            yield Static(id="msg")
            yield Static(id="counts")
        yield Footer()

    def on_mount(self):
        m = self.m
        self.sub_title = "image: %s · machine: %s%s" % (
            m.image or "(none, defaults unknown)",
            m.machine or "?",
            "  ·  READ-ONLY" if m.readonly else "",
        )
        t = self.table
        t.add_column("State", width=12, key="state")
        t.add_column("Package", width=36, key="pkg")
        t.add_column("Recipe", width=20, key="recipe")
        self._loaded = True
        self.rebuild()
        t.focus()
        for w in self.ctx.warnings:
            self.notify(w, severity="warning", timeout=10)
        if m.image_summary:
            self.notify(m.image_summary, title=m.image or "Image", timeout=8)
        self.say("Press ? for help")

    @property
    def table(self):
        return self.query_one("#table", DataTable)

    def say(self, text):
        self.query_one("#msg", Static).update(Text(text))

    def update_counts(self):
        adds = sum(1 for v in self.m.want.values() if v)
        rems = len(self.m.want) - adds
        self.query_one("#counts", Static).update(
            Text.assemble(
                ("+%d add" % adds, "bold green" if adds else "dim"),
                "  ",
                ("−%d remove" % rems, "bold red" if rems else "dim"),
                "  ",
                (self.filter_label(), "bold magenta"),
                (
                    "  ●unsaved"
                    if not self.ctx.changes.write_off and self.m.want != self.saved
                    else "",
                    "yellow",
                ),
                "  ",
                ("flat" if self.flat else "tree", "dim"),
                ("  +hidden" if self.show_all else "", "dim"),
            )
        )

    def check_action(self, action, parameters):
        # main-screen keys must not fire while a modal is open
        if isinstance(self.screen, ModalScreen):
            return False
        if action == "image_recipe" and not getattr(self.opts, "image_recipe", False):
            return False  # opt-in feature (--image-recipe): hidden from footer and keys
        return True

    # rows ---------------------------------------------------------------
    def row_ok(self, p, pn):
        m, needle = self.m, self.query_text.lower()
        if (
            needle
            and needle not in p.lower()
            and needle not in pn.lower()
            and needle not in m.summary.get(pn, "").lower()
            and needle not in m.description.get(pn, "").lower()
        ):
            return False
        if self.filter:
            kind, val = self.filter
            if kind == "selected" and not m.eff(p):
                return False
            if kind == "deps" and m.marker(p) != "[D]":
                return False
            if kind == "layer" and self.layer_of(pn) != val:
                return False
        if self.view_mode == 1:
            return m.eff(p)
        if self.view_mode == 2:
            return p in m.want
        if self.view_mode == 3:
            return m.eff(p) or p in m.closure() or p in m.forced
        return True

    def build_rows(self):
        m, out = self.m, []
        for pn in m.names:
            if not self.show_all and m.recipe_hidden(pn):
                continue
            ok = [p for p in m.visible_pkgs(pn, self.show_all) if self.row_ok(p, pn)]
            if not ok:
                continue
            if self.flat:
                out.extend(("p", pn, p) for p in ok)
            else:
                main = m.recipes[pn]["main"]
                out.append(("r", pn, None))
                if pn in self.expanded:
                    out.extend(("p", pn, p) for p in ok if p != main)
        return out

    @staticmethod
    def key_of(row):
        return "%s|%s|%s" % (row[0], row[1], row[2] or "")

    def state_cell(self, code):
        icon, label, style = STATE[code]
        return Text.assemble(
            (icon + " ", style),
            (label, "dim" if code != "[+]" and code != "[-]" else style),
        )

    def cells(self, row):
        kind, pn, pkg = row
        m, rec = self.m, self.m.recipes[pn]
        if kind == "p":
            if self.flat:
                return (self.state_cell(m.marker(pkg)), Text(pkg), Text(pn, "dim"))
            return (self.state_cell(m.marker(pkg)), Text("      " + pkg), Text(""))
        main = rec["main"]
        kids = len([p for p in m.visible_pkgs(pn, self.show_all) if p != main])
        total = kids + (1 if main else 0)
        arrow = "▾" if pn in self.expanded else "▸"
        name = Text.assemble((arrow + " ", "dim"), (pn, "bold"))
        if pn in self.marked:
            name.append("  ⚑", "bold yellow")
        return (
            self.state_cell(m.marker(main) if main else "---"),
            name,
            Text("%d pkg%s" % (total, "" if total == 1 else "s"), "dim"),
        )

    def current_row(self):
        t = self.table
        if t.row_count == 0:
            return None
        try:
            key = t.coordinate_to_cell_key(t.cursor_coordinate).row_key.value
        except Exception:
            return None
        kind, pn, pkg = key.split("|", 2)
        return (kind, pn, pkg or None)

    def pkg_of(self, row):
        kind, pn, pkg = row
        return pkg if kind == "p" else self.m.recipes[pn]["main"]

    def rebuild(self, top=False):
        if not self._loaded:
            return
        t = self.table
        prev = None if top else self.current_row()
        prev_idx = 0 if top else t.cursor_row
        rows = self.build_rows()
        with self.batch_update():
            t.clear()
            for r in rows:
                t.add_row(*self.cells(r), key=self.key_of(r))
            if rows:
                idx = prev_idx
                if prev is not None:
                    try:
                        idx = t.get_row_index(self.key_of(prev))
                    except Exception:
                        pass
                t.move_cursor(row=max(0, min(idx, len(rows) - 1)), animate=False)
        self.update_counts()
        self.refresh_detail()

    def refresh_states(self, pkgs):
        """Update only the state cells that changed (fast path for big lists)."""
        m, t = self.m, self.table
        for pkg in pkgs:
            pn = m.pkg2recipe.get(pkg)
            if pn is None:
                continue
            code = m.marker(pkg)
            for key in ("p|%s|%s" % (pn, pkg),) + (
                ("r|%s|" % pn,) if m.recipes[pn]["main"] == pkg else ()
            ):
                try:
                    t.update_cell(
                        key, "state", self.state_cell(code), update_width=False
                    )
                except Exception:
                    pass

    def after_change(self, old_closure, pkgs):
        if self.view_mode == 0 and not self.filter:
            self.refresh_states(set(pkgs) | (old_closure ^ self.m.closure()))
            self.update_counts()
            self.refresh_detail()
        else:
            self.rebuild()

    def schedule_rebuild(self):
        if self._search_timer is not None:
            self._search_timer.stop()
        self._search_timer = self.set_timer(0.15, lambda: self.rebuild(top=True))

    # detail panel -------------------------------------------------------
    def names_with_state(self, names):
        sel = self.m.selected()
        names = sorted(names)
        t = Text()
        for i, n in enumerate(names[:14]):
            if i:
                t.append(", ")
            style = "green" if n in sel else "yellow" if self.m.marker(n) == "[D]" else ""
            t.append(n, style)
        if len(names) > 14:
            t.append(" …", "dim")
        return t

    def refresh_detail(self):
        box = self.query_one("#detail-text", Static)
        row = self.current_row()
        if row is None:
            box.update(
                Text(
                    "\nNothing matches.\n\nPress Esc to clear the search,\nh / l for another tab, . for hidden items.",
                    "dim",
                )
            )
            return
        m = self.m
        kind, pn, _ = row
        rec = m.recipes[pn]
        pk = self.pkg_of(row)
        t = Text()
        t.append((pk or pn) + "\n", "bold underline")
        t.append("%s %s  ·  %s\n" % (pn, rec["pv"], rec["layer"]), "dim")
        if m.image_summary:
            t.append("\nImage (%s): %s\n" % (m.image or "-", m.image_summary), "dim")
        if pk:
            code = m.marker(pk)
            icon, label, style = STATE[code]
            t.append("\n")
            t.append(
                " %s %s " % (icon, label or "not installed"),
                "reverse " + (style or "dim"),
            )
            t.append("\n")
        loaded = pn in m.summary
        summ = m.summary.get(pn, "")
        desc = m.description.get(pn, "")
        t.append("\n")
        if not loaded:
            t.append("press i to fetch the recipe SUMMARY and DESCRIPTION", "dim italic")
        elif not summ and not desc:
            t.append("(recipe has no SUMMARY or DESCRIPTION)", "dim italic")
        else:
            if summ:
                t.append("Summary\n", "bold cyan")
                t.append(summ + "\n")
            # DESCRIPTION defaults to SUMMARY in bitbake.conf; don't show it twice
            if desc and desc != summ:
                t.append("\nDescription\n", "bold cyan")
                t.append(desc + "\n")
        t.append("\n")
        note = m.rules["notes"].get(pk or pn) or m.rules["notes"].get(pn)
        if note:
            t.append("\nNote  ", "bold yellow")
            t.append(note + "\n")
        if pk:
            code = m.marker(pk)
            reqs = m.requirers_installed(pk)
            if code == "[!]":
                t.append(
                    "\nInstalled by image features/bootstrap.\nIMAGE_INSTALL cannot remove it.\n",
                    "yellow",
                )
            elif code == "[D]":
                t.append("\nInstalled as a dependency of:\n", "yellow")
                t.append_text(
                    self.names_with_state(reqs) if reqs else Text("(advisory)", "dim")
                )
                t.append("\n")
            elif code == "[-]" and reqs:
                t.append(
                    "\nRemoved from IMAGE_INSTALL but still needed by:\n", "bold red"
                )
                t.append_text(self.names_with_state(reqs))
                t.append("\n")

        def section(title, body):
            t.append("\n" + title + "\n", "bold cyan")
            if isinstance(body, Text):
                t.append_text(body)
            else:
                t.append(body or "-", "" if body else "dim")
            t.append("\n")

        rd = (
            rec["rdepends"].get(pk, [])
            if pk
            else sorted({d for v in rec["rdepends"].values() for d in v})
        )
        section("Build deps", ", ".join(rec["depends"]))
        section("Runtime deps", ", ".join(rd))
        if pk:
            req = m.rev_rt.get(pk, set())
            section(
                "Required by  (green = selected, yellow = dependency)",
                self.names_with_state(req) if req else "",
            )
        if kind == "r":
            pk_all = m.visible_pkgs(pn, self.show_all)
            section("Packages", ", ".join(pk_all))
        box.update(t)

    @on(DataTable.RowHighlighted)
    def _highlight(self, event):
        self.refresh_detail()
        self.query_one("#detail", VerticalScroll).scroll_home(animate=False)

    @on(DataTable.RowSelected)
    def _selected(self, event):
        row = self.current_row()
        if row is None:
            return
        if self.flat or row[0] == "p":
            self.action_info()
        else:
            if row[1] in self.expanded:
                self.expanded.discard(row[1])
            else:
                self.expanded.add(row[1])
            self.rebuild()

    @on(Tabs.TabActivated)
    def _tab(self, event):
        if event.tab is None or not self._loaded:
            return
        self.view_mode = int(event.tab.id[4:])
        self.rebuild()

    @on(Input.Changed, "#search")
    def _search_changed(self, event):
        self.query_text = event.value
        self.schedule_rebuild()

    @on(Input.Submitted, "#search")
    def _search_done(self, event):
        self.table.focus()

    # actions ------------------------------------------------------------
    def action_down(self):
        self.table.action_cursor_down()

    def action_up(self):
        self.table.action_cursor_up()

    def _move_rows(self, step):
        t = self.table
        if t.row_count:
            t.move_cursor(
                row=max(0, min(t.row_count - 1, t.cursor_row + step)), animate=False
            )

    def action_down10(self):
        self._move_rows(10)

    def action_up10(self):
        self._move_rows(-10)

    def action_top(self):
        self.table.action_scroll_top()
        self.table.move_cursor(row=0)

    def action_bottom(self):
        self.table.move_cursor(row=max(0, self.table.row_count - 1))

    def action_search(self):
        self.query_one("#search", Input).focus()

    def action_clear(self):
        inp = self.query_one("#search", Input)
        inp.value = ""
        self.table.focus()

    def action_view(self):
        self.flat = not self.flat
        self.rebuild()
        self.say(
            "Flat package list" if self.flat else "Recipe tree: Enter expands a recipe"
        )

    def action_tab_left(self):
        self._move_tab(-1)

    def action_tab_right(self):
        self._move_tab(1)

    def _move_tab(self, step):
        i = max(0, min(len(MODES) - 1, self.view_mode + step))
        if i != self.view_mode:
            self.query_one(Tabs).active = "mode%d" % i

    # jump to a package that requires the current one ---------------------
    def row_key_for(self, pn, pkg):
        if not self.flat and pkg == self.m.recipes[pn]["main"]:
            return self.key_of(("r", pn, None))
        return self.key_of(("p", pn, pkg))

    def goto_recipe(self, pn):
        rec = self.m.recipes.get(pn)
        pkg = rec and (rec["main"] or (rec["packages"][0] if rec["packages"] else None))
        if not pkg:
            self.notify("%s has no packages to show" % pn, severity="warning")
            return
        self.goto_package(pkg, pn)

    def goto_package(self, pkg, pn=None):
        m = self.m
        pn = pn or m.pkg2recipe.get(pkg)
        if not pn or pn == self.ctx.UNKNOWN_RECIPE:
            self.notify("%s is not in the loaded metadata" % pkg, severity="warning")
            return
        relaxed = []
        for _ in range(4):
            if not self.flat and pkg != m.recipes[pn]["main"]:
                self.expanded.add(pn)
            self.rebuild()
            try:
                idx = self.table.get_row_index(self.row_key_for(pn, pkg))
            except Exception:
                idx = None
            if idx is not None:
                self.table.move_cursor(row=idx, animate=False)
                self.table.focus()
                self.say(
                    "Jumped to %s%s"
                    % (pkg, "  (cleared " + ", ".join(relaxed) + " to show it)" if relaxed else "")
                )
                return
            # row is filtered out: relax one filter at a time
            inp = self.query_one("#search", Input)
            if self.query_text:
                inp.value = ""
                self.query_text = ""
                relaxed.append("search")
            elif self.view_mode != 0:
                self.view_mode = 0
                self.query_one(Tabs).active = "mode0"
                relaxed.append("tab filter")
            elif self.filter:
                self.filter = None
                relaxed.append("filter")
            elif not self.show_all:
                self.show_all = True
                relaxed.append("hidden filter")
            else:
                break
        self.notify("Could not show %s in the list" % pkg, severity="warning")

    def action_jump_required(self):
        row = self.current_row()
        if row is None:
            return
        m = self.m
        pk = self.pkg_of(row)
        reqs = sorted(
            p
            for p in m.rev_rt.get(pk, ())
            if p != pk and m.pkg2recipe.get(p) not in (None, self.ctx.UNKNOWN_RECIPE)
        )
        if not reqs:
            self.notify("Nothing in the loaded metadata requires %s" % pk)
            return
        if len(reqs) == 1:
            self.goto_package(reqs[0])
            return
        items = []
        for p in reqs:
            icon, label, style = STATE[m.marker(p)]
            items.append((p, Text.assemble((icon + " ", style or "dim"), (p, "bold"), ("  " + label, "dim"))))
        self.push_screen(
            PickModal("Required by  (%s)" % pk, items), lambda p: p and self.goto_package(p)
        )

    def action_jump_depends(self):
        row = self.current_row()
        if row is None:
            return
        m, unknown = self.m, self.ctx.UNKNOWN_RECIPE
        pn = row[1]
        rec = m.recipes[pn]
        pk = self.pkg_of(row)
        rt = (
            rec["rdepends"].get(pk, [])
            if pk
            else sorted({d for v in rec["rdepends"].values() for d in v})
        )
        runtime = sorted(
            {p for p in rt if p != pk and m.pkg2recipe.get(p) not in (None, unknown)}
        )
        build = sorted(
            {d for d in rec["depends"] if d != pn and d in m.recipes and d != unknown}
        )
        if not runtime and not build:
            self.notify("%s has no dependencies in the loaded metadata" % (pk or pn))
            return
        if len(runtime) + len(build) == 1:
            self._depends_picked(("r:" if runtime else "b:") + (runtime or build)[0])
            return
        items = []
        for p in runtime:
            icon, label, style = STATE[m.marker(p)]
            items.append(("r:" + p, Text.assemble(
                ("runtime  ", "cyan"), (icon + " ", style or "dim"),
                (p, "bold"), ("  " + label, "dim"))))
        for d in build:
            main = m.recipes[d]["main"]
            icon, label, style = STATE[m.marker(main) if main else "---"]
            items.append(("b:" + d, Text.assemble(
                ("build    ", "magenta"), (icon + " ", style or "dim"),
                (d, "bold"), ("  " + label, "dim"))))
        self.push_screen(
            PickModal("Depends on  (%s)" % (pk or pn), items), self._depends_picked
        )

    def _depends_picked(self, oid):
        if not oid:
            return
        kind, name = oid.split(":", 1)
        if kind == "r":
            self.goto_package(name)
        else:
            self.goto_recipe(name)

    # filter (f) -----------------------------------------------------------
    def layer_of(self, pn):
        return self.m.recipes[pn]["layer"] or "(unknown)"

    def filter_label(self):
        if not self.filter:
            return ""
        kind, val = self.filter
        return "  filter: " + {
            "selected": "selected",
            "deps": "dependencies",
            "layer": "layer " + str(val),
        }[kind]

    def action_filter(self):
        cur = self.filter[0] if self.filter else None

        def lab(name, desc, on):
            return Text.assemble(
                ("● " if on else "  ", "cyan"), (name, "bold"), ("   " + desc, "dim")
            )

        items = [
            ("none", lab("No filter", "everything the tab and search allow", cur is None)),
            ("selected", lab("Selected", "enabled in the image (defaults + your adds)", cur == "selected")),
            ("deps", lab("Dependencies", "only installed as someone's dependency", cur == "deps")),
            ("layer", lab("Layer ▸", "where the recipe comes from", cur == "layer")),
        ]
        self.push_screen(
            PickModal("Filter", items, "enter choose    esc cancel"), self._filter_picked
        )

    def _filter_picked(self, oid):
        if not oid:
            return
        if oid == "layer":
            unknown = self.ctx.UNKNOWN_RECIPE
            cnt = Counter(self.layer_of(pn) for pn in self.m.recipes if pn != unknown)
            on = self.filter[1] if self.filter and self.filter[0] == "layer" else None
            items = [
                ("L:" + name, Text.assemble(
                    ("● " if name == on else "  ", "cyan"), (name, "bold"),
                    ("   %d recipe%s" % (n, "" if n == 1 else "s"), "dim")))
                for name, n in sorted(cnt.items())
            ]
            self.push_screen(
                PickModal("Filter by layer", items, "enter choose    esc cancel"),
                self._filter_picked,
            )
            return
        if oid.startswith("L:"):
            self.filter = ("layer", oid[2:])
        elif oid in ("selected", "deps"):
            self.filter = (oid, None)
        else:
            self.filter = None
        self.rebuild(top=True)
        self.say("Filter: " + (self.filter_label().strip()[len("filter: "):] or "none"))

    # changes.json (w / o) ---------------------------------------------------
    def action_save_changes(self):
        if self.blocked():
            return
        self.store_changes()

    def store_changes(self):
        """Write this image's changes to changes.json. True on success."""
        c = self.ctx.changes
        if c.write_off:
            self.notify("Not saving: %s" % c.write_off, severity="warning")
            return False
        err = self.ctx.save_changes(c.path, self.m.image, self.m.want)
        if err:
            self.notify(err, severity="error", timeout=10)
            return False
        self.saved = dict(self.m.want)
        self.update_counts()
        self.say("Saved %d change(s) for %s to %s" % (len(self.m.want), self.m.image, c.path))
        return True

    def action_import_changes(self):
        c, m = self.ctx.changes, self.m
        if self.blocked():
            return
        if c.read_off:
            self.notify("Not importing: %s" % c.read_off, severity="warning")
            return
        want, notes, found = self.ctx.load_changes(c.path, m.image)
        for n in notes:
            self.notify(n, severity="warning", timeout=10)
        if not found:
            self.notify("No saved changes for %s in %s" % (m.image, c.path))
            return
        skipped = sorted(p for p in want if p not in m.pkg2recipe)
        want = {p: v for p, v in want.items() if p in m.pkg2recipe}
        new = m.normalize(want)
        if new == m.want:
            self.say("Your changes already match %s" % c.path)
            return

        def do(ok=True):
            if not ok:
                return
            m.want.clear()
            m._closure = None
            for p, v in want.items():
                m.set_state(p, v)
            self.saved = m.normalize(self.ctx.load_changes(c.path, m.image)[0])
            self.rebuild()
            self.say("Imported %d change(s) from %s" % (len(m.want), c.path))
            if skipped:
                self.notify(
                    "Skipped unknown packages: %s" % ", ".join(skipped[:8]),
                    severity="warning",
                )

        if m.want:
            self.push_screen(
                ConfirmModal(
                    "Replace your %d current change(s) with the %d stored in\n%s ?"
                    % (len(m.want), len(new), c.path)
                ),
                do,
            )
        else:
            do()

    def action_hidden(self):
        self.show_all = not self.show_all
        self.rebuild()
        self.say(
            "Showing hidden items (native, cross, -dev, -dbg…)"
            if self.show_all
            else "Hidden items folded away"
        )

    def blocked(self):
        if self.m.readonly:
            self.notify(
                "READ-ONLY: metadata discovery failed, selection is disabled.",
                severity="error",
            )
            return True
        return False

    def action_toggle(self):
        row = self.current_row()
        if row is None or self.blocked():
            return
        pkg = self.pkg_of(row)
        if pkg is None:
            self.notify(
                "This recipe has no package named like itself. Press Enter to expand it (tree view)."
            )
            return
        mk = self.m.marker(pkg)
        if mk in ("[!]", "[D]") and not self.m.eff(pkg):
            self.notify(
                "%s is installed via %s. Press y to add it explicitly anyway."
                % (pkg, "image features" if mk == "[!]" else "a dependency")
            )
            return
        self.change(row, not self.m.eff(pkg))

    def action_enable(self):
        row = self.current_row()
        if row is not None and not self.blocked():
            self.change(row, True)

    def action_disable(self):
        row = self.current_row()
        if row is not None and not self.blocked():
            self.change(row, False)

    def action_reset(self):
        row = self.current_row()
        if row is None or self.blocked():
            return
        pkg = self.pkg_of(row)
        if pkg:
            old = set(self.m.closure())
            self.m.want.pop(pkg, None)
            self.m._closure = None
            self.after_change(old, [pkg])
            self.say("Reset %s to its default" % pkg)

    def change(self, row, val):
        m, r = self.m, self.m.rules
        pkg = self.pkg_of(row)
        if pkg is None:
            self.notify(
                "This recipe has no package named like itself; expand it with Enter (tree view)."
            )
            return
        if m.eff(pkg) == val:
            self.say("%s is already %s" % (pkg, "enabled" if val else "disabled"))
            return
        prompt = None
        if val:
            for a, b in r["conflicts"]:
                other = b if pkg == a else a if pkg == b else None
                if other and m.eff(other):
                    prompt = (
                        "%s conflicts with %s, which is enabled (rules).\n\nEnable anyway?"
                        % (pkg, other)
                    )
                    break
        elif pkg in r["protected"]:
            prompt = "%s is marked protected in your rules.\n\nRemove it anyway?" % pkg
        if prompt:
            self.push_screen(
                ConfirmModal(prompt), lambda ok: self.apply(pkg, val) if ok else None
            )
        else:
            self.apply(pkg, val)

    def apply(self, pkg, val):
        m, r = self.m, self.m.rules
        old = set(m.closure())
        touched = [pkg]
        m.set_state(pkg, val)
        if val:
            extra = []
            for dep in r["requires"].get(pkg, []):
                if dep in m.pkg2recipe and not m.eff(dep):
                    m.set_state(dep, True)
                    extra.append(dep)
                    touched.append(dep)
            deps = m.recipes[m.pkg2recipe[pkg]]["rdepends"].get(pkg, [])
            msg = "Added %s" % pkg
            if extra:
                msg += "  ·  rules also added: %s" % ", ".join(extra)
            if deps:
                msg += "  ·  bitbake pulls in: %s" % ", ".join(deps[:8])
            self.say(msg)
        else:
            reqs = m.requirers_installed(pkg)
            self.say("Removed %s from IMAGE_INSTALL" % pkg)
            if reqs:
                self.notify(
                    "%s is still needed by %s, so bitbake will keep installing it."
                    % (pkg, ", ".join(reqs[:6])),
                    severity="warning",
                    timeout=8,
                )
        self.after_change(old, touched)

    def action_info(self):
        row = self.current_row()
        if row is None:
            return
        pn = row[1]
        if pn in self.m.summary or pn == self.ctx.UNKNOWN_RECIPE:
            self.notify(
                "Summary already loaded"
                if pn in self.m.summary
                else "Not in the metadata"
            )
            return
        self.say("Fetching SUMMARY + DESCRIPTION for %s (read-only bitbake-getvar)…" % pn)
        self.fetch_summary(pn)

    @work(thread=True, exclusive=True, group="summary")
    def fetch_summary(self, pn):
        # one bitbake-getvar per variable, run one after the other: each call holds
        # bitbake.lock, so parallel calls make bitbake print an lsof "lock held by" table
        summ = self.ctx.get_var(self.opts.builddir, pn, "SUMMARY")
        desc = self.ctx.get_var(self.opts.builddir, pn, "DESCRIPTION")
        self.call_from_thread(self.summary_done, pn, summ, desc)

    def summary_done(self, pn, summ, desc):
        self.m.summary[pn] = summ
        self.m.description[pn] = desc
        self.say(
            "Loaded SUMMARY/DESCRIPTION for %s" % pn
            if (summ or desc)
            else "No SUMMARY or DESCRIPTION available for %s" % pn
        )
        self.refresh_detail()

    # detail panel scrolling ---------------------------------------------
    def _detail(self):
        return self.query_one("#detail", VerticalScroll)

    def action_detail_down(self):
        self._detail().scroll_relative(y=3, animate=False)

    def action_detail_up(self):
        self._detail().scroll_relative(y=-3, animate=False)

    def action_detail_page_down(self):
        d = self._detail()
        d.scroll_relative(y=max(1, d.size.height // 2), animate=False)

    def action_detail_page_up(self):
        d = self._detail()
        d.scroll_relative(y=-max(1, d.size.height // 2), animate=False)

    def action_commands(self):
        row = self.current_row()
        if row is None:
            return
        pn = row[1]
        text = "\n".join(self.ctx.commands_for(pn, self.m.recipes[pn], self.opts.layer))
        self.push_screen(TextModal("Commands for %s   (run these yourself)" % pn, text))

    def action_mark(self):
        row = self.current_row()
        if row is None:
            return
        pn = row[1]
        if pn in self.marked:
            self.marked.remove(pn)
            self.say("Unmarked %s" % pn)
        else:
            self.marked.append(pn)
            self.say("Marked %s: its commands are printed when you quit" % pn)
        self.rebuild()

    def action_presets(self):
        if self.blocked():
            return
        pre = self.m.rules["presets"]
        if not pre:
            self.notify("No presets in the rules json")
            return

        def done(name):
            if not name:
                return
            p, unknown = pre[name], []
            for key, val in (("enable", True), ("disable", False)):
                for pkg in p.get(key, []):
                    if pkg in self.m.pkg2recipe and self.ctx.PKG_RE.match(pkg):
                        self.m.set_state(pkg, val)
                    else:
                        unknown.append(pkg)
            self.rebuild()
            self.say("Applied preset %s" % name)
            if unknown:
                self.notify(
                    "Skipped unknown packages: %s" % ", ".join(unknown),
                    severity="warning",
                )

        self.push_screen(PresetModal(pre), done)

    def output_text(self):
        c = self.ctx
        return "\n".join(c.output_text(self.m, self.opts, c.colon, c.fp, self.initial))

    def action_output(self):
        self.push_screen(
            TextModal(
                "Paste into conf/local.conf  (nothing was written)", self.output_text()
            )
        )

    def action_image_recipe(self):
        c = self.ctx
        self.push_screen(
            TextModal(
                "Make your own image based on %s  (nothing was written)"
                % (self.m.image or "-"),
                "\n".join(c.image_recipe_steps(self.m, self.opts, c.colon)),
            )
        )

    def action_help(self):
        text = HELP
        if getattr(self.opts, "image_recipe", False):
            text += "\nOPTIONAL    r  steps to make your own image recipe based on --image (--image-recipe)\n"
        self.push_screen(TextModal("bbmenu help", text, copyable=False))

    def action_quit_app(self):
        can_save = (
            not self.ctx.changes.write_off
            and not self.m.readonly
            and self.m.want != self.saved
        )
        if not can_save and self.m.want == self.initial:
            self.exit()
            return
        msg = "Quit?\n\nThe local.conf block is printed in your terminal afterwards."
        if can_save:
            msg += "\n\nYour changes for %s are not stored in %s yet." % (
                self.m.image,
                os.path.basename(self.ctx.changes.path),
            )

        def done(answer):
            if answer == "quit":
                self.exit()
            elif answer == "save" and self.store_changes():
                self.exit()

        self.push_screen(QuitModal(msg, can_save), done)


def run_tui(ctx):
    app = BBMenu(ctx)
    app.run()
    return app
