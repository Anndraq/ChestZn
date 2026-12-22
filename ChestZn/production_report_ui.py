"""Independent print history with explicit source and a preview of the actual CSV dataset."""
from functools import partial
from threading import Thread

from PySide6.QtCore import QDate, QDateTime, QTime, Qt, Signal
from PySide6.QtWidgets import (QComboBox, QDateTimeEdit, QDialog, QFileDialog, QGridLayout,
    QHBoxLayout, QLabel, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem, QTabWidget,
    QVBoxLayout, QAbstractItemView, QHeaderView)

import production_report as report


class PrintReportDialog(QDialog):
    loaded = Signal(int, object, str)
    PAGE = 150
    FIELDS = (("point","Точка"),("operator","Оператор"),("node_id","ПК"),("scanner","Сканер"),
              ("printer","Принтер"),("event","Событие"),("status","Результат"))

    def __init__(self, parent, pc_name, get_sql_config=None, can_server=lambda: False):
        super().__init__(parent)
        self.pc_name, self.get_sql_config, self.can_server = pc_name, get_sql_config, can_server
        self.rows = []; self.visible_rows = []; self.snapshot = None; self.page = self.generation = 0
        self.setWindowTitle("История и отчёт по печати"); self.resize(1080,680)
        layout = QVBoxLayout(self)
        self.source = QComboBox(); self.source.addItem("Этот ПК (локальная история)","local")
        if can_server():
            self.source.addItem("SQL Server (назначенные партии всех рабочих ПК)","sql")
            self.source.setCurrentIndex(1)
        self.source_note = QLabel(); self.source_note.setWordWrap(True)
        self.source_note.setTextFormat(Qt.PlainText)
        top = QHBoxLayout(); top.addWidget(QLabel("Источник")); top.addWidget(self.source,1)
        self.start = QDateTimeEdit(QDateTime(QDate.currentDate(),QTime(0,0)))
        self.end = QDateTimeEdit(QDateTime(QDate.currentDate().addDays(1),QTime(0,0)))
        for name,field in (("С",self.start),("До (не включая)",self.end)):
            field.setDisplayFormat("dd.MM.yyyy HH:mm");field.setCalendarPopup(True); top.addWidget(QLabel(name));top.addWidget(field)
        self.run = QPushButton("Показать"); self.run.clicked.connect(self.refresh); top.addWidget(self.run)
        layout.addLayout(top);layout.addWidget(self.source_note)
        self.selectors = {}; grid=QGridLayout()
        for i,(key,caption) in enumerate(self.FIELDS):
            field=QComboBox(); field.addItem("Все",None); field.setMinimumContentsLength(6); self.selectors[key]=field
            r,c=divmod(i,4);grid.addWidget(QLabel(caption),r,c*2); grid.addWidget(field,r,c*2+1)
            field.currentIndexChanged.connect(self.apply)
        layout.addLayout(grid)
        self.tabs=QTabWidget()
        self.summary=self._table(); self.details=self._table()
        self.tabs.addTab(self.summary,"Итоги по постам и операторам")
        self.tabs.addTab(self.details,"События и причины ошибок")
        layout.addWidget(self.tabs,1)
        info=QLabel(report.MEANING);info.setWordWrap(True); layout.addWidget(info)
        bottom=QHBoxLayout(); self.status=QLabel(); self.status.setTextFormat(Qt.PlainText);self.status.setWordWrap(True);bottom.addWidget(self.status,1)
        self.prev=QPushButton("Назад"); self.next=QPushButton("Дальше")
        self.prev.clicked.connect(partial(self.move,-1)); self.next.clicked.connect(partial(self.move,1))
        bottom.addWidget(self.prev);bottom.addWidget(self.next)
        self.save=QPushButton("Экспорт отчёта CSV"); self.save.clicked.connect(self.export); bottom.addWidget(self.save);layout.addLayout(bottom)
        self.loaded.connect(self.finish)
        self.tabs.currentChanged.connect(self.switch_tab)
        self.source.currentIndexChanged.connect(self.invalidate);self.start.dateTimeChanged.connect(self.invalidate);self.end.dateTimeChanged.connect(self.invalidate)
        self.invalidate()

    def _table(self):
        tab=QTableWidget();tab.setEditTriggers(QAbstractItemView.NoEditTriggers)
        tab.setSelectionBehavior(QAbstractItemView.SelectRows);tab.setAlternatingRowColors(True)
        tab.verticalHeader().hide();tab.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        return tab

    @staticmethod
    def fill(table, headers, keys, data):
        table.setUpdatesEnabled(False)
        try:
            table.setColumnCount(len(keys));table.setHorizontalHeaderLabels(headers);table.setRowCount(len(data))
            for n,item in enumerate(data):
                for j,key in enumerate(keys):
                    text=str(report.pretty(key,item.get(key)));cell=QTableWidgetItem(text);cell.setToolTip(text);table.setItem(n,j,cell)
        finally:
            table.setUpdatesEnabled(True)

    def invalidate(self,*_):
        self.generation+=1; self.snapshot=None;self.rows=[]; self.visible_rows=[]
        self.source_note.setText(report.SERVER if self.source.currentData()=="sql" else report.LOCAL)
        self.details.setRowCount(0);self.summary.setRowCount(0)
        self.save.setEnabled(False); self.prev.setEnabled(False);self.next.setEnabled(False)
        for field in self.selectors.values():
            field.blockSignals(True);field.clear();field.addItem("Все",None);field.blockSignals(False)
        self.status.setText("Выберите период и нажмите «Показать».")

    def refresh(self):
        self.invalidate(); generation=self.generation; source=self.source.currentData()
        try:
            start,end=report.period(*(x.dateTime().toPython().replace(tzinfo=None) for x in (self.start,self.end)))
            config=None
            if source=="sql":
                if not self.can_server(): raise ValueError("Серверный отчёт доступен только на Мастер-ПК.")
                config=self.get_sql_config()
                if not config.get("server"): raise ValueError("SQL Server не настроен. Можно выбрать локальную историю этого ПК.")
        except Exception as exc:
            self.status.setText(str(exc));return
        self.run.setEnabled(False);self.status.setText("Читаю историю…")
        def load():
            try:
                if source=="sql":
                    from mssql import MSSQLManager
                    data=MSSQLManager(config).production_events(start,end)
                else: data=report.local_events(start,end,self.pc_name)
                payload=(source,start,end,data);error=""
            except Exception as exc:
                payload=None
                # Driver errors can contain connection attributes: show only a safe diagnostic.
                import logging
                logging.getLogger("dotmark.report").warning("Отчёт по печати недоступен (%s)",type(exc).__name__)
                error=str(exc) if isinstance(exc,ValueError) and str(exc).startswith("Более ") else "Не удалось прочитать историю выбранного источника. Проверьте соединение и права на чтение; пустой отчёт не сформирован."
            try: self.loaded.emit(generation,payload,error)
            except RuntimeError: pass  # dialog already closed
        Thread(target=load,daemon=True).start()

    def finish(self,generation,payload,error):
        self.run.setEnabled(True)
        if generation!=self.generation: return
        if error:
            self.status.setText(error);return
        source,start,end,self.rows=payload
        if source == "sql" and not self.rows:
            self.status.setText("За этот период с рабочих ПК нет полученных событий. "
                                "Проверьте синхронизацию или откройте локальную историю на нужном ПК.")
            return
        self.snapshot=(start,end,report.SERVER if source=="sql" else report.LOCAL)
        node_names={item.get("node_id"):str(item.get("pc_name") or "ПК") for item in self.rows}
        for key,_ in self.FIELDS:
            field=self.selectors[key];field.blockSignals(True)
            def display(value):
                if key=="operator":
                    node,oid,name=value
                    return (name or "Не указан")+(f" · №{oid}" if oid else " · ID не указан")+f" · {node}"
                if key=="node_id":
                    return (node_names.get(value) or "Имя не записано")+" · "+str(value or "ID не указан")
                return str(report.pretty(key,value))
            vals={self.keyvalue(row,key) for row in self.rows}
            for val in sorted(vals,key=display): field.addItem(display(val),val)
            field.blockSignals(False)
        self.apply()

    @staticmethod
    def keyvalue(row,key):
        if key=="operator": return (row.get("node_id") or "",row.get("operator_id") or 0,row.get("operator") or "")
        return row.get(key) or ""

    def apply(self,*_):
        if not self.snapshot:return
        self.page=0
        # Read Qt selections once, not once per event. Filtering a large
        # snapshot should only do ordinary Python comparisons.
        active = [(key, field.currentData()) for key, field in self.selectors.items()
                  if field.currentIndex() != 0]
        self.visible_rows = ([row for row in self.rows
                              if all(self.keyvalue(row, key) == value for key, value in active)]
                             if active else list(self.rows))
        groups=report.grouped(self.visible_rows)
        self._groups=groups
        self.redraw()
        self.save.setEnabled(True)

    def switch_tab(self,*_):
        self.page=0
        if self.snapshot: self.redraw()

    def move(self,delta,*_):
        self.page=max(0,self.page+delta); self.redraw()

    def redraw(self):
        # Both tabs use the same page number; no UI materialisation of the whole warehouse history.
        first=self.page*self.PAGE; end=first+self.PAGE
        self.fill(self.summary, (*report.GROUP_LABELS,*report.METRIC_LABELS),(*report.GROUP,*report.METRICS),self._groups[first:end])
        self.fill(self.details,report.DETAIL_LABELS,report.DETAIL,self.visible_rows[first:end])
        self.prev.setEnabled(first>0); self.next.setEnabled(end<len(self.visible_rows if self.tabs.currentIndex() else self._groups))
        self.status.setText(f"Групп: {len(self._groups)}. Событий: {len(self.visible_rows)}. Страница {self.page+1}. CSV содержит все отфильтрованные строки.")

    def export(self):
        if not self.snapshot or (self.source.currentData()=="sql" and not self.can_server()): return
        filename,_=QFileDialog.getSaveFileName(self,"Сохранить отчёт по печати","dotmark_print.csv","Таблица CSV (*.csv)")
        if not filename:return
        try:
            report.export_csv(filename,self.visible_rows,*self.snapshot,
                filters=[caption+": "+self.selectors[key].currentText() for key,caption in self.FIELDS])
        except OSError:
            QMessageBox.warning(self,"Экспорт","Файл не сохранён. Проверьте папку и не открыт ли файл в Excel.");return
        self.status.setText(f"Отчёт сохранён: {filename}")
