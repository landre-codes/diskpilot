from __future__ import annotations

import csv
import threading
from pathlib import Path

import pytest
from openpyxl import load_workbook

import app.services.exporter as exporter_module
from app.services.exporter import (
    _atomic_write,
    safe_spreadsheet_text,
    write_csv,
    write_xlsx,
)
from app.services.model import Node, ScanResult, Suggestion
from appshell.tasks import TaskCancelled


def _csv_rows(path: Path) -> list[list[str]]:
    delimiter, _ = exporter_module._csv_format()
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.reader(handle, delimiter=delimiter))


def _scan(tmp_path: Path) -> tuple[ScanResult, list[Node]]:
    root = Node(path=str(tmp_path), name="=raiz", is_dir=True, dirs=1)
    node = Node(
        path="=1+1",
        name="=1+1.txt",
        is_dir=False,
        size=10,
        files=1,
        error="+ERRO",
    )
    result = ScanResult(
        roots=[root],
        total_size=10,
        total_files=1,
        total_dirs=1,
        errors=1,
        suggestions=[
            Suggestion(
                key="=CHAVE",
                title="=HYPERLINK(\"http://exemplo\")",
                description="+descricao",
                savings=10,
                count=1,
                confidence="safe",
                icon="cache",
                note="@nota",
                paths=["-caminho"],
            )
        ],
    )
    return result, [node]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("=1+1", "'=1+1"),
        ("+1", "'+1"),
        ("-1", "'-1"),
        ("@x", "'@x"),
        ("  =1+1", "'  =1+1"),
        ("\t=1+1", "'\t=1+1"),
        ("\r=1+1", "'\r=1+1"),
        ("normal.txt", "normal.txt"),
        ("", ""),
        (10, 10),
        (None, None),
    ],
)
def test_safe_spreadsheet_text(value, expected) -> None:
    assert safe_spreadsheet_text(value) == expected


def test_csv_neutralizes_formula_like_fields(tmp_path: Path) -> None:
    result, files = _scan(tmp_path)
    output = tmp_path / "export.csv"
    write_csv(result, [], files, str(output))

    rows = _csv_rows(output)

    assert rows[1][2] == "'=1+1"
    assert rows[1][3] == "'=1+1.txt"
    assert isinstance(rows[1][11], str)
    assert rows[1][12] == "'+ERRO"
    assert rows[1][13] == "GB"
    assert rows[1][14] == "item"
    assert rows[-1][2] == "'-caminho"
    assert rows[-1][14] == "sugestao_path"
    assert rows[-1][17] == "safe"
    assert files[0].path == "=1+1"
    assert files[0].name == "=1+1.txt"
    assert files[0].error == "+ERRO"


@pytest.mark.parametrize(
    ("delimiter", "decimal_point"),
    [(";", ","), (",", ".")],
)
def test_csv_uses_regional_separators(
    tmp_path: Path,
    monkeypatch,
    delimiter: str,
    decimal_point: str,
) -> None:
    monkeypatch.setattr(
        exporter_module,
        "_csv_format",
        lambda: (delimiter, decimal_point),
    )
    result, files = _scan(tmp_path)
    output = tmp_path / "decimais.csv"
    write_csv(result, [], files, str(output))

    with output.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle, delimiter=delimiter))
    expected_gb = f"0{decimal_point}000"
    expected_pct = f"100{decimal_point}00"
    assert rows[1][5] == expected_gb
    assert rows[1][6] == expected_pct
    assert rows[-1][19] == expected_gb


def test_xlsx_keeps_numeric_values_as_numbers(tmp_path: Path) -> None:
    result, files = _scan(tmp_path)
    output = tmp_path / "numeros.xlsx"
    write_xlsx(result, [], files, str(output))

    workbook = load_workbook(output, data_only=False)
    top = workbook["Top 1000"]
    assert top["F2"].value == 0.0
    assert top["G2"].value == 100.0
    assert top["F2"].data_type == "n"
    assert top["G2"].data_type == "n"


def test_atomic_write_preserves_target_on_failure(tmp_path: Path) -> None:
    target = tmp_path / "dados.csv"
    target.write_text("original", encoding="utf-8")

    def fail(temp: Path) -> None:
        temp.write_text("parcial", encoding="utf-8")
        raise OSError("falha simulada")

    with pytest.raises(OSError):
        _atomic_write(target, fail)

    assert target.read_text(encoding="utf-8") == "original"
    assert not list(tmp_path.glob("dados.tmp-*"))


def test_atomic_write_cancels_before_replacing_target(
    tmp_path: Path,
) -> None:
    target = tmp_path / "dados.csv"
    target.write_text("original", encoding="utf-8")
    cancel = threading.Event()

    def write_and_cancel(temp: Path) -> None:
        temp.write_text("novo", encoding="utf-8")
        cancel.set()

    with pytest.raises(TaskCancelled):
        _atomic_write(target, write_and_cancel, cancel)

    assert target.read_text(encoding="utf-8") == "original"
    assert not list(tmp_path.glob("dados.tmp-*"))


def test_csv_export_preserves_existing_target_on_failure(
    tmp_path: Path, monkeypatch
) -> None:
    result, files = _scan(tmp_path)
    target = tmp_path / "saida.csv"
    target.write_text("original", encoding="utf-8")

    def fail(*_args, **_kwargs) -> None:
        raise OSError("falha no meio da gravação")

    monkeypatch.setattr(
        "app.services.exporter._write_csv_file",
        fail,
    )
    with pytest.raises(OSError):
        write_csv(result, [], files, str(target))

    assert target.read_text(encoding="utf-8") == "original"
    assert not list(tmp_path.glob("saida.tmp-*"))


@pytest.mark.parametrize(
    ("delimiter", "decimal_point"),
    [(";", ","), (",", ".")],
)
def test_xlsx_all_tabs_follow_locale_and_keep_numeric_columns(
    tmp_path: Path,
    monkeypatch,
    delimiter: str,
    decimal_point: str,
) -> None:
    monkeypatch.setattr(
        exporter_module,
        "_csv_format",
        lambda: (delimiter, decimal_point),
    )
    gib = 1024**3
    root = Node(
        path=str(tmp_path),
        name="raiz",
        is_dir=True,
        dirs=2,
        size=3 * gib,
        files=2,
    )
    folder = Node(
        path=str(tmp_path / "pasta"),
        name="pasta",
        is_dir=True,
        dirs=1,
        size=3 * gib,
        files=2,
    )
    leaf = Node(
        path=str(tmp_path / "pasta" / "arquivo.bin"),
        name="arquivo.bin",
        is_dir=False,
        size=3 * gib,
        files=1,
    )
    result = ScanResult(
        roots=[root],
        total_size=3 * gib,
        total_files=2,
        total_dirs=2,
        elapsed=1.234,
    )
    history = [
        {
            "version": 1,
            "started_at": 100.0,
            "total_size": 4 * gib,
            "total_files": 2,
            "total_dirs": 2,
            "safe_savings": 0,
            "review_savings": 0,
            "index_entries": 3,
            "roots": [
                {"path": str(tmp_path), "size": 4 * gib, "files": 2, "dirs": 2}
            ],
        },
        {
            "version": 1,
            "started_at": 200.0,
            "total_size": 3 * gib,
            "total_files": 2,
            "total_dirs": 2,
            "safe_savings": 0,
            "review_savings": 0,
            "index_entries": 3,
            "roots": [
                {"path": str(tmp_path), "size": 3 * gib, "files": 2, "dirs": 2}
            ],
        },
    ]
    output = tmp_path / "locale.xlsx"
    write_xlsx(result, [folder], [leaf], str(output), history=history)

    workbook = load_workbook(output, data_only=False)
    summary = workbook["Resumo"]
    gain = workbook["Ganho verificado"]
    top = workbook["Top 1000"]

    expected_3gb = f"3{decimal_point}0 GB"
    expected_4gb = f"4{decimal_point}0 GB"
    expected_1gb = f"1{decimal_point}0 GB"
    assert summary["B5"].value == expected_3gb
    assert summary["B6"].value == 3 * gib
    assert summary["C16"].value == expected_3gb
    assert summary["D16"].value == 3 * gib

    assert gain["B9"].value == expected_4gb
    assert gain["C9"].value == 4 * gib
    assert gain["B10"].value == expected_3gb
    assert gain["C10"].value == 3 * gib
    assert gain["B11"].value == expected_1gb
    assert gain["C11"].value == gib

    assert top["F2"].value == 3.0
    assert top["G2"].value == 100.0


def test_xlsx_sanitizes_control_characters(tmp_path: Path) -> None:
    result, files = _scan(tmp_path)
    files[0].error = "erro\x01quebrado"
    result.suggestions[0].note = "nota\x1f"
    output = tmp_path / "controles.xlsx"

    write_xlsx(result, [], files, str(output))

    workbook = load_workbook(output, data_only=False)
    top = workbook["Top 1000"]
    suggestions = workbook["Sugestões"]
    assert "\x01" not in top["M2"].value
    assert "\uFFFD" in top["M2"].value
    assert "\x1f" not in suggestions["H2"].value
    assert "\uFFFD" in suggestions["H2"].value


def test_cancel_before_export_preserves_target(tmp_path: Path) -> None:
    result, files = _scan(tmp_path)
    target = tmp_path / "cancelado.csv"
    target.write_text("original", encoding="utf-8")
    cancel = threading.Event()
    cancel.set()

    with pytest.raises(TaskCancelled):
        write_csv(result, [], files, str(target), cancel=cancel)
    assert target.read_text(encoding="utf-8") == "original"

    xlsx = tmp_path / "cancelado.xlsx"
    with pytest.raises(TaskCancelled):
        write_xlsx(result, [], files, str(xlsx), cancel=cancel)
    assert not xlsx.exists()


def test_xlsx_keeps_formula_like_fields_as_text(tmp_path: Path) -> None:
    result, files = _scan(tmp_path)
    output = tmp_path / "export.xlsx"
    write_xlsx(result, [], files, str(output))

    workbook = load_workbook(output, data_only=False)
    top = workbook["Top 1000"]
    assert top["C2"].value == "=1+1"
    assert top["C2"].data_type == "s"
    assert top["D2"].value == "=1+1.txt"
    assert top["D2"].data_type == "s"
    assert top["F2"].value == 0.0
    assert top["F2"].number_format == "0.000"
    assert top["M2"].value == "+ERRO"
    assert top["M2"].data_type == "s"
    assert top["N2"].value == "GB"

    suggestions = workbook["Sugestões"]
    assert suggestions["B2"].value == "=HYPERLINK(\"http://exemplo\")"
    assert suggestions["B2"].data_type == "s"
    assert suggestions["C2"].value == "+descricao"
    assert suggestions["C2"].data_type == "s"
    assert suggestions["H2"].value == "@nota"
    assert suggestions["H2"].data_type == "s"
    assert suggestions["I2"].value == 1

    paths = workbook["Caminhos das sugestões"]
    assert paths["F2"].value == "-caminho"
    assert paths["F2"].data_type == "s"

    for sheet in workbook.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if isinstance(cell.value, str) and cell.value.startswith(
                    ("=", "+", "-", "@")
                ):
                    assert cell.data_type == "s"


def test_suggestion_paths_are_exported_one_per_row(tmp_path: Path) -> None:
    suggestion = Suggestion(
        key="caches",
        title="Caches",
        description="Pastas regeneráveis",
        savings=2 * 1024**3,
        count=2,
        confidence="safe",
        icon="delete-outline",
        paths=[r"C:\dados\cache1", r"C:\dados\cache2"],
    )
    result = ScanResult(total_size=2 * 1024**3, suggestions=[suggestion])

    output = tmp_path / "sugestoes.xlsx"
    write_xlsx(result, [], [], str(output))
    workbook = load_workbook(output, data_only=True)
    paths = workbook["Caminhos das sugestões"]
    assert paths.max_row == 3
    assert paths["F2"].value == r"C:\dados\cache1"
    assert paths["F3"].value == r"C:\dados\cache2"

    csv_path = tmp_path / "sugestoes.csv"
    write_csv(result, [], [], str(csv_path))
    suggestion_rows = [row for row in _csv_rows(csv_path)[1:] if row[14] == "sugestao_path"]
    assert [row[2] for row in suggestion_rows] == [
        r"C:\dados\cache1",
        r"C:\dados\cache2",
    ]


def test_xlsx_includes_verified_gain_sheet(tmp_path: Path) -> None:
    result, files = _scan(tmp_path)
    root = str(tmp_path)
    history = [
        {
            "version": 1,
            "started_at": 100.0,
            "total_size": 1000,
            "total_files": 2,
            "total_dirs": 1,
            "safe_savings": 0,
            "review_savings": 0,
            "index_entries": 3,
            "roots": [
                {
                    "path": root,
                    "size": 1000,
                    "files": 2,
                    "dirs": 1,
                }
            ],
        },
        {
            "version": 1,
            "started_at": 200.0,
            "total_size": 600,
            "total_files": 2,
            "total_dirs": 1,
            "safe_savings": 100,
            "review_savings": 50,
            "index_entries": 3,
            "roots": [
                {
                    "path": root,
                    "size": 600,
                    "files": 2,
                    "dirs": 1,
                }
            ],
        },
    ]
    output = tmp_path / "export.xlsx"

    write_xlsx(result, [], files, str(output), history=history)

    workbook = load_workbook(output, data_only=False)
    assert "Ganho verificado" in workbook.sheetnames
    values = [
        cell.value
        for row in workbook["Ganho verificado"].iter_rows()
        for cell in row
        if cell.value is not None
    ]
    assert "Redução líquida observada" in values
    assert "400 B" in values
    assert "Comparável" in values
    assert "Sim" in values
    assert "Histórico de snapshots" in values
