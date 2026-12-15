"""Aba Letra do expandido: a letra da faixa, com a linha cantada destacada e centralizada.

Letras sincronizadas acompanham a posição da música (clicar numa linha pula para ela); sem
sincronia, o texto aparece inteiro para rolar. Rolar com o mouse pausa o acompanhamento por
alguns segundos.
"""
from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk, Pango  # noqa: E402

from hyprspot.lyrics import Lyrics, current_index  # noqa: E402
from hyprspot.state import AppState, clock_ms, position_now  # noqa: E402
from hyprspot.ui.common import label, toggle_class  # noqa: E402

TICK_MS = 100
LEAD_MS = 200          # acende a linha um pouco antes: o olho chega antes da voz
MANUAL_HOLD_MS = 3500  # depois de rolar à mão, espera isso antes de voltar a acompanhar
ANCHOR = 0.36          # a linha atual fica a ~1/3 da altura, como nos apps de música
ANIM_US = 380_000
BREAK = "♪"


def lyric_classes(i: int, now: int) -> tuple[bool, bool]:
    """(passada, atual) da linha `i` quando a cantada é `now`."""
    return i < now, i == now


class LyricsView(Gtk.Box):
    def __init__(self, state: AppState, on_seek: Callable[[int], None], on_retry: Callable[[], None]):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, margin_start=10, margin_end=10)
        self.add_css_class("hs-lyrics")
        self.state, self.on_seek, self.on_retry = state, on_seek, on_retry
        self._built: tuple | None = None
        self._rows: list[Gtk.Widget] = []
        self._lines: tuple[tuple[int, str], ...] = ()
        self._idx: int | None = None
        self._need_scroll = False
        self._jump = True
        self._manual_until = 0
        self._anim: tuple[float, float, int] | None = None
        self._anim_id = 0

        # "Sincronizada" (acompanha a música) ou "Sem sincronia" (só o texto)
        self.head = label("", "hs-section", "hs-ly-head")
        self.append(self.head)

        self.stack = Gtk.Stack(vexpand=True, transition_type=Gtk.StackTransitionType.CROSSFADE,
                               transition_duration=150)
        self.stack.add_named(self._build_message(), "msg")
        self.stack.add_named(self._build_lines(), "lines")
        self.append(self.stack)

        state.connect("changed", self._on_changed)
        self.connect("map", self._on_map)
        GLib.timeout_add(TICK_MS, self._tick)
        self.refresh()

    # ------------------------------------------------------------------ build
    def _build_message(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, valign=Gtk.Align.CENTER,
                      margin_start=18, margin_end=18, margin_bottom=24)
        self.msg_icon = Gtk.Image.new_from_icon_name("media-view-subtitles-symbolic")
        self.msg_icon.set_pixel_size(28)
        self.msg_icon.add_css_class("hs-ly-icon")
        self.msg_title = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER)
        self.msg_title.add_css_class("hs-ly-msg")
        self.msg_sub = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER)
        self.msg_sub.add_css_class("hs-set-caption")
        self.retry = Gtk.Button(label="Tentar de novo", halign=Gtk.Align.CENTER, margin_top=4)
        self.retry.add_css_class("hs-pill")
        self.retry.set_focus_on_click(False)
        self.retry.connect("clicked", lambda *_: self.on_retry())
        for w in (self.msg_icon, self.msg_title, self.msg_sub, self.retry):
            box.append(w)
        return box

    def _build_lines(self) -> Gtk.Widget:
        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1, margin_top=6, margin_bottom=0)
        self.scroll = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.scroll.set_child(self.content)
        wheel = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        wheel.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        wheel.connect("scroll", self._on_wheel)
        self.scroll.add_controller(wheel)
        return self.scroll

    def _line(self, i: int, ms: int | None, text: str) -> Gtk.Widget:
        lab = Gtk.Label(label=text or BREAK, xalign=0, wrap=True)
        lab.set_wrap_mode(Pango.WrapMode.WORD_CHAR)  # palavras longas não estouram a largura
        if ms is None:  # sem sincronia: só texto
            lab.add_css_class("hs-lyric")
            lab.add_css_class("plain")
            if not text:
                lab.set_label(" ")  # separa as estrofes
            return lab
        b = Gtk.Button()
        b.set_child(lab)
        b.add_css_class("hs-lyric")
        if not text:
            b.add_css_class("pause")
        b.set_focus_on_click(False)
        b.connect("clicked", lambda *_: self._seek(ms))
        return b

    # ------------------------------------------------------------------ estado → tela
    def _message(self, icon: str, title: str, sub: str = "", retry: bool = False) -> None:
        self.msg_icon.set_from_icon_name(icon)
        self.msg_title.set_label(title)
        self.msg_sub.set_label(sub)
        self.msg_sub.set_visible(bool(sub))
        self.retry.set_visible(retry)
        self.head.set_visible(False)
        self.stack.set_visible_child_name("msg")

    def refresh(self) -> None:
        st = self.state
        track = st.playback.track
        if track is None:
            self._message("media-view-subtitles-symbolic", "Nada tocando",
                          "Toque uma música para ver a letra aqui.")
            return
        if st.lyrics_uri != track.uri or st.lyrics_status in ("idle", "loading"):
            self._message("media-view-subtitles-symbolic", "Procurando a letra…")
            return
        if st.lyrics_status == "error":
            self._message("network-offline-symbolic", st.lyrics_error or "Não deu para buscar a letra",
                          "As letras vêm do LRCLIB, que não respondeu agora.", retry=True)
            return
        lyr: Lyrics | None = st.lyrics
        if lyr is None or not lyr.found:
            name = f"“{track.title}”" if track.title else "esta música"
            self._message("media-view-subtitles-symbolic", "Sem letra para esta música",
                          f"O LRCLIB, acervo aberto de onde vêm as letras, ainda não tem {name}.")
            return
        if lyr.instrumental:
            self._message("music-note-symbolic", "Instrumental", "Esta faixa não tem letra.")
            return
        self._show_lines(track.uri, lyr)

    def _show_lines(self, uri: str, lyr: Lyrics) -> None:
        self.head.set_label("Sincronizada" if lyr.synced else "Sem sincronia")
        self.head.set_visible(True)
        toggle_class(self.head, "synced", lyr.synced)
        self.stack.set_visible_child_name("lines")
        if self._built == (uri, lyr):
            return
        self._built = (uri, lyr)
        while (child := self.content.get_first_child()) is not None:
            self.content.remove(child)
        self._lines = lyr.lines
        if lyr.synced:
            self._rows = [self._line(i, ms, text) for i, (ms, text) in enumerate(lyr.lines)]
        else:
            self._rows = [self._line(i, None, text) for i, text in enumerate(lyr.plain)]
        for w in self._rows:
            self.content.append(w)
        src = label("Letra: LRCLIB (lrclib.net)", "hs-set-caption")
        src.set_margin_top(14)
        src.set_margin_start(6)
        self.content.append(src)
        self._idx = None
        self._manual_until = 0
        self._jump = True
        self._cancel_anim()
        self.scroll.get_vadjustment().set_value(0)

    def _on_changed(self, _s, what: str) -> None:
        if what in ("lyrics", "playback"):
            self.refresh()

    def _on_map(self, *_a) -> None:
        # ao abrir a aba, vai direto para a linha atual (sem animar da primeira até ela)
        self._idx = None
        self._jump = True
        self._manual_until = 0

    # ------------------------------------------------------------------ acompanhar a música
    def current(self) -> int:
        pb = self.state.playback
        return current_index(self._lines, position_now(pb, clock_ms()) + LEAD_MS)

    def _tick(self) -> bool:
        if not self.get_mapped() or not self._lines or self.stack.get_visible_child_name() != "lines":
            return True
        idx = self.current()
        if idx != self._idx:
            self._idx = idx
            for i, w in enumerate(self._rows):
                past, now = lyric_classes(i, idx)
                toggle_class(w, "past", past)
                toggle_class(w, "now", now)
            self._need_scroll = True
        if self._need_scroll and clock_ms() >= self._manual_until:
            if self._scroll_to_current():
                self._need_scroll = False
        return True

    def _scroll_to_current(self) -> bool:
        adj = self.scroll.get_vadjustment()
        page = adj.get_page_size()
        if page <= 0:
            return False
        # espaço embaixo para a última linha também poder subir até a altura da atual
        tail = int(page * (1 - ANCHOR))
        if self.content.get_margin_bottom() != tail:
            self.content.set_margin_bottom(tail)
            return False  # o tamanho muda no próximo quadro; rola no próximo tique
        if self._idx is None or self._idx < 0:
            target = 0.0
        else:
            ok, rect = self._rows[self._idx].compute_bounds(self.content)
            if not ok or (rect.get_height() <= 0):
                return False  # ainda sem tamanho: tenta no próximo tique
            target = rect.get_y() + rect.get_height() / 2 - page * ANCHOR
        target = max(adj.get_lower(), min(target, adj.get_upper() - page))
        if self._jump:
            self._jump = False
            self._cancel_anim()
            adj.set_value(target)
        else:
            self._animate_to(target)
        return True

    def _animate_to(self, target: float) -> None:
        adj = self.scroll.get_vadjustment()
        if abs(adj.get_value() - target) < 1:
            return
        clock = self.scroll.get_frame_clock()
        if clock is None:
            adj.set_value(target)
            return
        self._anim = (adj.get_value(), target, clock.get_frame_time())
        if not self._anim_id:
            self._anim_id = self.scroll.add_tick_callback(self._anim_step)

    def _anim_step(self, _w, clock) -> bool:
        if self._anim is None:
            self._anim_id = 0
            return GLib.SOURCE_REMOVE
        start, target, t0 = self._anim
        t = min(1.0, (clock.get_frame_time() - t0) / ANIM_US)
        eased = 1 - (1 - t) ** 3
        self.scroll.get_vadjustment().set_value(start + (target - start) * eased)
        if t >= 1:
            self._anim, self._anim_id = None, 0
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def _cancel_anim(self) -> None:
        if self._anim_id:
            self.scroll.remove_tick_callback(self._anim_id)
        self._anim, self._anim_id = None, 0

    def _on_wheel(self, *_a) -> bool:
        self._manual_until = clock_ms() + MANUAL_HOLD_MS
        self._need_scroll = True  # volta para a linha atual quando a pausa acabar
        self._cancel_anim()
        return False

    def _seek(self, ms: int) -> None:
        self._manual_until = 0
        self._need_scroll = True
        self.on_seek(ms)
