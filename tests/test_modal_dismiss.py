"""Vinted's own dialogs must not eat our clicks.

A "Proof of authenticity" dialog opens by itself on bags and designer items.
The Save draft button stays visible behind it, so Playwright's click is
intercepted and the entire filled form is discarded unsaved.
"""
from app.platforms.vinted import selectors as S
from app.platforms.vinted.adapter import VintedAdapter as V


class FakeModal:
    def __init__(self, open_dialog, closers=()):
        self.open_dialog = open_dialog
        self.closers = set(closers)
        self.clicked = []
        self.escapes = 0

    def evaluate(self, _js, *_args):
        return self.open_dialog

    def locator(self, selector):
        modal = self

        class Loc:
            @property
            def first(self):
                return self

            def click(self, timeout=None):
                if selector not in modal.closers:
                    from playwright.sync_api import Error
                    raise Error("not there")
                modal.clicked.append(selector)
                modal.open_dialog = False
        return Loc()

    def get_by_role(self, _role, name=None, exact=None):
        modal = self

        class Loc:
            @property
            def first(self):
                return self

            def click(self, timeout=None):
                if name not in modal.closers:
                    from playwright.sync_api import Error
                    raise Error("not there")
                modal.clicked.append(name)
                modal.open_dialog = False
        return Loc()

    @property
    def keyboard(self):
        modal = self

        class Keyboard:
            def press(self, _key):
                modal.escapes += 1
                modal.open_dialog = False
        return Keyboard()


def dismiss(page):
    return V.__new__(V)._dismiss_modal(page)


def test_no_dialog_means_nothing_to_do():
    page = FakeModal(open_dialog=False)
    assert dismiss(page) is False
    assert page.clicked == [] and page.escapes == 0


def test_a_dialog_is_closed_by_its_close_button():
    page = FakeModal(True, closers={S.MODAL_CLOSE_BUTTONS[0]})
    assert dismiss(page) is True
    assert page.clicked == [S.MODAL_CLOSE_BUTTONS[0]]
    assert page.open_dialog is False


def test_falls_back_to_the_close_label():
    page = FakeModal(True, closers={"Close"})
    assert dismiss(page) is True
    assert page.clicked == ["Close"]


def test_escape_is_the_last_resort():
    page = FakeModal(True)                 # nothing clickable
    assert dismiss(page) is True
    assert page.escapes == 1


def test_the_close_texts_dont_include_anything_destructive():
    # "Delete", "Remove" would be catastrophic on a dialog like this.
    for text in S.MODAL_CLOSE_TEXTS:
        assert not any(word in text.lower()
                       for word in ("delete", "remove", "publish", "upload"))
