"""Небольшая стопка уведомлений в отдельной строке состояния."""
from html import escape

from PySide6.QtCore import QEasingCurve, QPoint, QPropertyAnimation, QTimer, Qt
from PySide6.QtWidgets import QLabel, QMainWindow, QSizePolicy, QWidget

from styles import set_state


class _ToastNotice(QLabel):
    def __init__(self, parent, text, kind):
        super().__init__(parent)
        self.message = str(text)
        self.line = " ".join(self.message.splitlines())
        self.setObjectName("toastMessage")
        self.setTextFormat(Qt.PlainText)
        self.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.setFocusPolicy(Qt.NoFocus)
        self.setAccessibleName("Уведомление")
        self.setAccessibleDescription(self.message)
        set_state(self, {"error": "err", "warning": "warn", "success": "ok"}.get(kind, kind))
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setTimerType(Qt.PreciseTimer)
        self.slide = QPropertyAnimation(self, b"pos", self)
        self.slide.setDuration(170)
        self.slide.setEasingCurve(QEasingCurve.OutCubic)

    def fit(self, max_width, height):
        self.resize(min(max_width, self.fontMetrics().horizontalAdvance(self.line) + 26), height)
        # Contents rect already accounts for the QSS border/padding in Qt.
        shown = self.fontMetrics().elidedText(
            self.line, Qt.ElideRight, self.contentsRect().width()
        )
        self.setText(shown)
        self.setToolTip(("<qt>" + escape(self.message).replace("\n", "<br>") + "</qt>")
                        if shown != self.message else "")


class Toast(QWidget):
    MAX_VISIBLE = 3
    DEFAULT_DURATION = 5000
    _ROW_HEIGHT = 24
    _GAP = 4

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self._notices = []
        self._mounted = False
        self.setFocusPolicy(Qt.NoFocus)
        policy = QSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        policy.setRetainSizeWhenHidden(True)
        self.setSizePolicy(policy)
        self.setFixedHeight(self.MAX_VISIBLE * self._ROW_HEIGHT + (self.MAX_VISIBLE - 1) * self._GAP)
        self.hide()

    def show_message(self, text: str, kind: str = "", duration: int = DEFAULT_DURATION):
        target = getattr(self.window(), "toast", None)
        if isinstance(target, Toast) and target is not self:
            target.show_message(text, kind, duration)
            return

        if not self._mounted:
            parent = self.parentWidget()
            if isinstance(parent, QMainWindow):
                parent.statusBar().addPermanentWidget(self, 1)
            elif parent.layout() is not None:
                if parent.layout().indexOf(self) < 0:
                    parent.layout().addWidget(self)
            else:
                return
            self._mounted = True

        if len(self._notices) >= self.MAX_VISIBLE:
            self._discard(self._notices[-1])
        notice = _ToastNotice(self, text, kind)
        notice.timer.timeout.connect(lambda: self._expire(notice))
        self._notices.insert(0, notice)
        self.show()
        notice.move(max(0, self.width() - 26), self.height())
        self._arrange(animate=True, new_notice=notice)
        notice.show()
        notice.timer.start(max(0, duration))

    def _discard(self, notice):
        self._notices.remove(notice)
        notice.timer.stop()
        notice.slide.stop()
        notice.hide()
        notice.deleteLater()

    def _expire(self, notice):
        if notice not in self._notices:
            return
        self._discard(notice)
        if self._notices:
            self._arrange(animate=True)
        else:
            self.hide()

    def _arrange(self, animate=False, new_notice=None):
        width = max(1, self.width())
        for i, notice in enumerate(self._notices):
            notice.slide.stop()
            inset = min(i * 8, width - 1)
            notice.fit(width - inset, self._ROW_HEIGHT)
            x = width - inset - notice.width()
            end = QPoint(x, self.height() - self._ROW_HEIGHT - (self._ROW_HEIGHT + self._GAP) * i)
            if notice is new_notice:
                notice.move(x, self.height())
            if animate and notice.pos() != end:
                notice.slide.setStartValue(notice.pos())
                notice.slide.setEndValue(end)
                notice.slide.start()
            else:
                notice.move(end)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._arrange()
