from PyQt6 import QtWidgets, QtGui, QtCore
import json
import os
import re
import zlib
from typing import Any, Dict, List, Optional, Tuple
from functools import partial
from collections import OrderedDict

# Utility: validators & helpers
HEX_RE = re.compile(r"^(0x)?[0-9a-fA-F]+$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

def show_error(parent, title: str, text: str):
    QtWidgets.QMessageBox.critical(parent, title, text)

def show_info(parent, title: str, text: str):
    QtWidgets.QMessageBox.information(parent, title, text)

def qint_validator() -> QtGui.QIntValidator:
    return QtGui.QIntValidator()

def qregex_validator(pattern: re.Pattern):
    return QtGui.QRegularExpressionValidator(
        QtCore.QRegularExpression(pattern.pattern)
    )

def is_valid_value(dtype: str, value: str) -> Tuple[bool, str]:
    if dtype == "integer":
        try:
            int(value)
            return True, ""
        except Exception:
            return False, "Must be an integer."
    elif dtype == "string":
        return (len(value) > 0, "Must be a non-empty string.")
    elif dtype in ("hex", "hex-le", "hex-be"):
        return (bool(HEX_RE.match(value)), "Must be hexadecimal (e.g. 0x1A2B or 1A2B).")
    elif dtype == "uuid":
        return (bool(UUID_RE.match(value)), "Must be a UUID (e.g. 550e8400-e29b-41d4-a716-446655440000).")
    elif dtype == "timestamp":
        return (len(value) > 0, "Timestamp must be a non-empty string.")
    else:
        return True, ""

def normalize_dtype(raw: Optional[str]) -> Tuple[str, Optional[str]]:
    """
    Map spec 'data_type' to GUI dtype. If it's a primitive, return ('integer'/'uuid'/'hex'/'string'/'timestamp', None).
    If it's a reference to another field (e.g., 'PackageVersionStringType'), return ('string', typed_by_name).
    """
    if not raw:
        return "string", None
    r = raw.lower()
    primitives = {
        "int": "integer",
        "integer": "integer",
        "uuid": "uuid",
        "string": "string",
        "hex": "hex",
        "hex-le": "hex-le",
        "hex-be": "hex-be",
        "timestamp": "timestamp",
    }
    if r in primitives:
        return primitives[r], None
    return "string", raw

def json_decode_to_label_value_map(decode_obj: Dict[str, Any]) -> Dict[str, Any]:
    """
    Spec uses: {"0x1":"ASCII", "0x2":"UTF8", ...}
    numeric value for the UI: {"ASCII":1, "UTF8":2, ...}
    """
    mapping: Dict[str, Any] = {}
    for k, label in decode_obj.items():
        if isinstance(k, str) and k.lower().startswith("0x"):
            try:
                val = int(k, 16)
            except Exception:
                continue
        else:
            try:
                val = int(k)
            except Exception:
                continue
        mapping[str(label)] = val
    return mapping

def compute_checksum(header_dict: Dict[str, Any]) -> int:
    temp = dict(header_dict)
    temp.pop("PackageHeaderChecksum", None)
    payload = json.dumps(temp, sort_keys=False, separators=(",", ":")).encode("utf-8")
    return zlib.crc32(payload) & 0xFFFFFFFF

# Data model
class FieldDef:
    def __init__(self,
                 name: str,
                 dtype: Optional[str] = None,
                 decode: Optional[Dict[str, Any]] = None,
                 typed_by: Optional[str] = None):
        self.name = name
        self.dtype = dtype
        self.decode = decode  # label -> numeric value
        self.typed_by = typed_by

class GroupDef:
    def __init__(self,
                 group_name: str,
                 count_field_name: str,
                 fields: List[FieldDef]):
        self.group_name = group_name
        self.count_field_name = count_field_name
        self.fields = fields

class SpecModel:
    def __init__(self):
        self.main_fields: List[FieldDef] = []
        self.groups: List[GroupDef] = []

# nested JSON format
class SpecLoader:
    def parse(self, raw_text: str) -> SpecModel:
        spec = json.loads(raw_text)
        model = SpecModel()

        def walk(obj: Dict[str, Any]):
            for key, value in obj.items():
                if isinstance(value, dict):
                    # 1) Repeated group: object with 'count'
                    if "count" in value:
                        count_field = value["count"]
                        group_fields: List[FieldDef] = []
                        for subkey, subval in value.items():
                            if subkey == "count":
                                continue
                            if isinstance(subval, dict) and ("data_type" in subval or "data type" in subval):
                                raw_dt = subval.get("data_type", subval.get("data type"))
                                dtype, typed_by = normalize_dtype(raw_dt)
                                decode_map = None
                                if "decode" in subval and isinstance(subval["decode"], dict):
                                    decode_map = json_decode_to_label_value_map(subval["decode"])
                                group_fields.append(FieldDef(name=subkey, dtype=dtype, decode=decode_map, typed_by=typed_by))
                        model.groups.append(GroupDef(group_name=key, count_field_name=count_field, fields=group_fields))
                        # Ensure the count anchor exists in main fields
                        if not any(f.name == count_field for f in model.main_fields):
                            model.main_fields.append(FieldDef(name=count_field, dtype="integer"))
                    # 2) Simple field: object with 'data_type' (ignore 'length', 'info')
                    elif "data_type" in value or "data type" in value:
                        raw_dt = value.get("data_type", value.get("data type"))
                        dtype, typed_by = normalize_dtype(raw_dt)
                        decode_map = None
                        if "decode" in value and isinstance(value["decode"], dict):
                            decode_map = json_decode_to_label_value_map(value["decode"])
                        model.main_fields.append(FieldDef(name=key, dtype=dtype, decode=decode_map, typed_by=typed_by))
                    else:
                        walk(value)
                else:
                    pass

        walk(spec)
        return model

# Header loader
class HeaderLoader:
    def parse(self, raw_text: str, spec_model: SpecModel) -> Dict[str, Any]:
        # Try JSON first (preferred for your flow)
        try:
            return json.loads(raw_text)
        except Exception:
            # Minimal flat dump fallback (optional)
            out: Dict[str, Any] = {}
            lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
            current_group_name: Optional[str] = None
            current_group_records: List[Dict[str, Any]] = []
            current_record: Optional[Dict[str, Any]] = None
            groups_by_name = {g.group_name: g for g in spec_model.groups}
            group_first_field = {g.group_name: (g.fields[0].name if g.fields else None) for g in spec_model.groups}

            def flush_record():
                nonlocal current_record
                if current_record is not None:
                    current_group_records.append(current_record)
                    current_record = None

            def flush_group():
                nonlocal current_group_name, current_group_records
                if current_group_name and current_group_name in groups_by_name:
                    out[current_group_name] = current_group_records[:]
                current_group_name = None
                current_group_records = []

            i = 0
            while i < len(lines):
                ln = lines[i]
                # "Name Value"
                m = re.match(r"^\s*([A-Za-z0-9_]+)\s+(.*)$", ln)
                if not m:
                    i += 1
                    continue
                name, rest = m.group(1), m.group(2).strip()

                # Detect record start
                for gname, first_field in group_first_field.items():
                    if first_field and name == first_field:
                        flush_record()
                        current_group_name = gname
                        current_record = {}
                        break

                # Preserve hex-like strings verbatim; only parse pure integers
                if HEX_RE.match(rest):
                    val = rest
                else:
                    try:
                        val_int = int(rest, 0)
                        val = val_int
                    except Exception:
                        val = rest

                if current_record is not None and current_group_name:
                    current_record[name] = val
                else:
                    out[name] = val
                i += 1

            flush_record()
            flush_group()
            return out

# Nested dialog for repeated entries

class RepeatedDialog(QtWidgets.QDialog):
    def __init__(self, parent,
                 group: GroupDef,
                 count_value: int,
                 initial_records: Optional[List[Dict[str, Any]]] = None):
        super().__init__(parent)
        self.setWindowTitle(f"Edit {group.group_name} ({count_value} record(s))")
        self.group = group
        self.count = max(0, count_value)
        self.current_index = 0
        self.records: List[Dict[str, Any]] = initial_records[:] if initial_records else [{} for _ in range(self.count)]
        if len(self.records) != self.count:
            self.records = (self.records + [{} for _ in range(self.count)])[:self.count]

        self.form_widget = QtWidgets.QWidget(self)
        self.form_layout = QtWidgets.QFormLayout(self.form_widget)
        self.per_field_widgets: Dict[str, QtWidgets.QWidget] = {}

        self.prev_btn = QtWidgets.QPushButton("Previous")
        self.next_btn = QtWidgets.QPushButton("Next")
        self.ok_btn = QtWidgets.QPushButton("OK")
        self.cancel_btn = QtWidgets.QPushButton("Cancel")

        nav_layout = QtWidgets.QHBoxLayout()
        nav_layout.addWidget(self.prev_btn)
        nav_layout.addWidget(self.next_btn)
        nav_layout.addStretch()
        nav_layout.addWidget(self.ok_btn)
        nav_layout.addWidget(self.cancel_btn)

        outer = QtWidgets.QVBoxLayout(self)
        outer.addWidget(self.form_widget)
        outer.addLayout(nav_layout)

        self.prev_btn.clicked.connect(self.on_prev)
        self.next_btn.clicked.connect(self.on_next)
        self.ok_btn.clicked.connect(self.on_ok)
        self.cancel_btn.clicked.connect(self.reject)

        self.rebuild_form()
        self.load_current_values()
        self.update_nav_state()

    def rebuild_form(self):
        while self.form_layout.count():
            item = self.form_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self.per_field_widgets.clear()

        for f in self.group.fields:
            label = QtWidgets.QLabel(f.name)
            if f.decode:
                combo = QtWidgets.QComboBox()
                for k in f.decode.keys():  # labels
                    combo.addItem(k)
                self.form_layout.addRow(label, combo)
                self.per_field_widgets[f.name] = combo
            else:
                line = QtWidgets.QLineEdit()
                if f.dtype == "integer":
                    line.setValidator(qint_validator())
                elif f.dtype in ("hex", "hex-le", "hex-be"):
                    line.setValidator(qregex_validator(HEX_RE))
                elif f.dtype == "uuid":
                    line.setValidator(qregex_validator(UUID_RE))
                elif f.dtype == "timestamp":
                    pass  # non-empty checked later
                self.form_layout.addRow(label, line)
                self.per_field_widgets[f.name] = line

    def load_current_values(self):
        if self.count == 0:
            return
        rec = self.records[self.current_index]
        for f in self.group.fields:
            w = self.per_field_widgets.get(f.name)
            if w is None:
                continue
            val = rec.get(f.name)
            if isinstance(w, QtWidgets.QComboBox):
                if val is None:
                    w.setCurrentIndex(0)
                else:
                    label_to_select = None
                    if f.decode:
                        for label, raw in f.decode.items():
                            if raw == val or str(raw) == str(val):
                                label_to_select = label
                                break
                    if label_to_select is None:
                        label_to_select = str(val)
                    idx = w.findText(label_to_select)
                    w.setCurrentIndex(idx if idx >= 0 else 0)
            elif isinstance(w, QtWidgets.QLineEdit):
                w.setText("" if val is None else str(val))

    def collect_current_values(self) -> Tuple[bool, str, Dict[str, Any]]:
        rec_out: Dict[str, Any] = {}
        for f in self.group.fields:
            w = self.per_field_widgets[f.name]
            if isinstance(w, QtWidgets.QComboBox):
                label = w.currentText()
                if f.decode and label in f.decode:
                    rec_out[f.name] = f.decode[label]  # store numeric code
                else:
                    rec_out[f.name] = label
            elif isinstance(w, QtWidgets.QLineEdit):
                text = w.text().strip()
                ok, msg = is_valid_value(f.dtype or "string", text)
                if not ok:
                    return False, f"{f.name}: {msg}", {}
                rec_out[f.name] = int(text) if f.dtype == "integer" else text
        return True, "", rec_out

    def on_prev(self):
        ok, msg, rec = self.collect_current_values()
        if not ok:
            show_error(self, "Invalid input", msg)
            return
        self.records[self.current_index] = rec
        if self.current_index > 0:
            self.current_index -= 1
            self.load_current_values()
            self.update_nav_state()

    def on_next(self):
        ok, msg, rec = self.collect_current_values()
        if not ok:
            show_error(self, "Invalid input", msg)
            return
        self.records[self.current_index] = rec
        if self.current_index < self.count - 1:
            self.current_index += 1
            self.load_current_values()
            self.update_nav_state()

    def on_ok(self):
        ok, msg, rec = self.collect_current_values()
        if not ok:
            show_error(self, "Invalid input", msg)
            return
        if self.count > 0:
            self.records[self.current_index] = rec
        self.accept()

    def update_nav_state(self):
        self.prev_btn.setEnabled(self.current_index > 0)
        self.next_btn.setEnabled(self.current_index < self.count - 1)

# Main Window

class MainWindow(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("PLDM Header Builder")
        self.resize(980, 700)

        self.spec_model: Optional[SpecModel] = None

        self.load_spec_btn = QtWidgets.QPushButton("Load Spec")
        self.load_header_btn = QtWidgets.QPushButton("Load Header")
        self.save_btn = QtWidgets.QPushButton("Save")
        self.clear_btn = QtWidgets.QPushButton("Clear")

        top_bar = QtWidgets.QHBoxLayout()
        top_bar.addWidget(self.load_spec_btn)
        top_bar.addWidget(self.load_header_btn)
        top_bar.addStretch()
        top_bar.addWidget(self.clear_btn)
        top_bar.addWidget(self.save_btn)

        self.load_spec_btn.clicked.connect(self.on_load_spec)
        self.load_header_btn.clicked.connect(self.on_load_header)
        self.save_btn.clicked.connect(self.on_save)
        self.clear_btn.clicked.connect(self.on_clear)

        self.form_scroll = QtWidgets.QScrollArea()
        self.form_scroll.setWidgetResizable(True)
        self.form_container = QtWidgets.QWidget()
        self.form_layout = QtWidgets.QFormLayout(self.form_container)
        self.form_scroll.setWidget(self.form_container)

        central = QtWidgets.QWidget()
        outer = QtWidgets.QVBoxLayout(central)
        outer.addLayout(top_bar)
        outer.addWidget(self.form_scroll)
        self.setCentralWidget(central)

        self.field_widgets: Dict[str, QtWidgets.QWidget] = {}
        self.group_buttons: Dict[str, QtWidgets.QPushButton] = {}
        self.group_records: Dict[str, List[Dict[str, Any]]] = {}

    # ---- Spec / UI ----

    def on_load_spec(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Open spec.json", "", "JSON Files (*.json)")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = f.read()
        except Exception as e:
            show_error(self, "Failed to load spec file", f"{type(e).__name__}: {e}")
            return

        loader = SpecLoader()
        try:
            self.spec_model = loader.parse(raw)
            if not self.spec_model or (not self.spec_model.main_fields and not self.spec_model.groups):
                show_error(self, "Spec parse error", "No fields/groups found in spec.")
                return
        except Exception as e:
            show_error(self, "Spec parse error", f"{type(e).__name__}: {e}")
            return

        self.rebuild_form()
        show_info(self, "Spec loaded", f"Loaded: {os.path.basename(path)}")

    def rebuild_form(self):
        while self.form_layout.count():
            item = self.form_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self.field_widgets.clear()
        self.group_buttons.clear()
        self.group_records.clear()

        if not self.spec_model:
            return

        groups_by_count: Dict[str, GroupDef] = {g.count_field_name: g for g in self.spec_model.groups}

        for f in self.spec_model.main_fields:
            label = QtWidgets.QLabel(f.name)
            if f.decode:
                combo = QtWidgets.QComboBox()
                for k in f.decode.keys():  # labels
                    combo.addItem(k)
                self.form_layout.addRow(label, combo)
                self.field_widgets[f.name] = combo
            else:
                line = QtWidgets.QLineEdit()
                if f.dtype == "integer":
                    line.setValidator(qint_validator())
                    if f.name in groups_by_count:
                        line.textChanged.connect(lambda *_, nm=f.name: self.on_count_changed(nm))
                elif f.dtype in ("hex", "hex-le", "hex-be"):
                    line.setValidator(qregex_validator(HEX_RE))
                elif f.dtype == "uuid":
                    line.setValidator(qregex_validator(UUID_RE))
                elif f.dtype == "timestamp":
                    pass
                self.form_layout.addRow(label, line)
                self.field_widgets[f.name] = line

            if f.name in groups_by_count:
                g = groups_by_count[f.name]
                btn = QtWidgets.QPushButton(f"Edit {g.group_name}")
                btn.setEnabled(False)
                btn.clicked.connect(partial(self.open_repeated_dialog, f.name, g))
                self.form_layout.addRow(QtWidgets.QLabel(""), btn)
                self.group_buttons[f.name] = btn
                self.group_records[f.name] = []

    def on_count_changed(self, count_field_name: str):
        w = self.field_widgets.get(count_field_name)
        if not isinstance(w, QtWidgets.QLineEdit):
            return
        txt = w.text().strip()
        try:
            val = int(txt)
        except Exception:
            val = 0
        btn = self.group_buttons.get(count_field_name)
        if btn:
            btn.setEnabled(val > 0)

    def open_repeated_dialog(self, count_field_name: str, group: GroupDef):
        w = self.field_widgets[count_field_name]
        cnt = 0
        if isinstance(w, QtWidgets.QLineEdit):
            try:
                cnt = int(w.text().strip())
            except Exception:
                cnt = 0
        if cnt <= 0:
            show_error(self, "Invalid count", f"{count_field_name} must be a positive integer.")
            return

        existing = self.group_records.get(count_field_name) or []
        if len(existing) != cnt:
            if len(existing) < cnt:
                existing = existing + [{} for _ in range(cnt - len(existing))]
            else:
                existing = existing[:cnt]

        dlg = RepeatedDialog(self, group=group, count_value=cnt, initial_records=existing)
        if dlg.exec():
            self.group_records[count_field_name] = dlg.records
            show_info(self, "Repeated entries saved", f"{group.group_name}: {len(dlg.records)} record(s).")

    # ---- Save / Load / Clear ----
    def on_save(self):
        if not self.spec_model:
            show_error(self, "No spec loaded", "Load a spec first.")
            return

        # Use OrderedDict to preserve field insertion order and put checksum last
        output: OrderedDict[str, Any] = OrderedDict()
        failures: List[str] = []

        def collect_field_value(f: FieldDef):
            w = self.field_widgets.get(f.name)
            if w is None:
                return
            if isinstance(w, QtWidgets.QComboBox):
                # Store numeric code when decode exists (e.g., ASCII -> 1)
                label = w.currentText()
                if f.decode and label in f.decode:
                    output[f.name] = f.decode[label]
                else:
                    output[f.name] = label
            elif isinstance(w, QtWidgets.QLineEdit):
                text = w.text().strip()
                ok, msg = is_valid_value(f.dtype or "string", text)
                if not ok:
                    failures.append(f"{f.name}: {msg}")
                else:
                    output[f.name] = int(text) if f.dtype == "integer" else text

        # Collect main fields in declared order      
        for f in self.spec_model.main_fields:
            if f.name == "PackageHeaderChecksum":
                continue
            collect_field_value(f)

        if failures:
            show_error(self, "Invalid input", "\n".join(failures))
            return

        # Add repeated groups (arrays) right after fields
        groups_by_count: Dict[str, GroupDef] = {g.count_field_name: g for g in self.spec_model.groups}
        for count_field, group in groups_by_count.items():
            recs = self.group_records.get(count_field, [])
            key = group.group_name
            count_in_main = output.get(count_field, 0)
            if count_in_main != len(recs):
                show_error(self, "Count mismatch",
                           f"{count_field} = {count_in_main} but {len(recs)} record(s) present for {key}.")
                return
            output[key] = recs

        # Compute checksum EXCLUDING the checksum field
        payload_dict = dict(output)
        payload_dict.pop("PackageHeaderChecksum", None)
        output_checksum = compute_checksum(payload_dict)

        # Append checksum LAST
        output["PackageHeaderChecksum"] = output_checksum

        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "Save pldm_header.json", "pldm_header.json", "JSON Files (*.json)"
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                # Keep insertion order and checksum at the end
                json.dump(output, f, indent=2, sort_keys=False)
        except Exception as e:
            show_error(self, "Failed to save", f"{type(e).__name__}: {e}")
            return
        show_info(self, "Saved", os.path.basename(path))

    def on_load_header(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Open pldm_header.json", "", "JSON Files (*.json)")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = f.read()
        except Exception as e:
            show_error(self, "Failed to load header", f"{type(e).__name__}: {e}")
            return

        if not self.spec_model:
            show_error(self, "No spec loaded", "Load a spec first.")
            return

        loader = HeaderLoader()
        try:
            hdr = loader.parse(raw, self.spec_model)
        except Exception as e:
            show_error(self, "Header parse error", f"{type(e).__name__}: {e}")
            return

        # Fill main fields
        for f in self.spec_model.main_fields:
            w = self.field_widgets.get(f.name)
            if w is None:
                continue
            val = hdr.get(f.name)
            if val is None:
                continue
            if isinstance(w, QtWidgets.QComboBox):
                label_to_select = None
                # If stored numeric matches decode, map back to label; else use the string as-is
                if f.decode:
                    for label, raw in f.decode.items():
                        if raw == val or str(raw) == str(val):
                            label_to_select = label
                            break
                if label_to_select is None:
                    label_to_select = str(val)
                idx = w.findText(label_to_select)
                w.setCurrentIndex(idx if idx >= 0 else 0)
            elif isinstance(w, QtWidgets.QLineEdit):
                w.setText(str(val))

        # Fill groups
        for g in self.spec_model.groups:
            recs = hdr.get(g.group_name)
            if isinstance(recs, list):
                self.group_records[g.count_field_name] = recs
                btn = self.group_buttons.get(g.count_field_name)
                if btn:
                    btn.setEnabled(len(recs) > 0)
                cnt_w = self.field_widgets.get(g.count_field_name)
                if isinstance(cnt_w, QtWidgets.QLineEdit):
                    cnt_w.setText(str(len(recs)))

        show_info(self, "Header loaded", os.path.basename(path))

    def on_clear(self):
        for w in self.field_widgets.values():
            if isinstance(w, QtWidgets.QComboBox):
                w.setCurrentIndex(0)
            elif isinstance(w, QtWidgets.QLineEdit):
                w.clear()
        for count_field, btn in self.group_buttons.items():
            self.group_records[count_field] = []
            btn.setEnabled(False)
        show_info(self, "Cleared", "All fields and nested records were cleared.")

def main():
    app = QtWidgets.QApplication([])
    mw = MainWindow()
    mw.show()
    app.exec()

if __name__ == "__main__":
    main()