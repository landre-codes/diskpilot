"""Exportação dos resultados da análise em CSV, XLSX e XLSB."""

from __future__ import annotations

import csv
import logging
import os
import re
import shutil
import tempfile
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QLocale

from appshell.tasks import TaskCancelled

from .. import APP_NAME
from appshell.utils import (
    cached_file_author,
    cached_file_owner,
    format_bytes as _format_bytes,
    format_datetime,
)
from .history import compare_snapshots
from .model import Node, ScanResult


logger = logging.getLogger("diskpilot.exporter")


def default_export_dir() -> str:
    home = Path.home()
    for name in ("Downloads", "Documents", "Documentos"):
        candidate = home / name
        if candidate.is_dir():
            return str(candidate)
    return str(home)


def default_export_path(prefix: str, extension: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    return str(Path(default_export_dir()) / f"DiskPilot-{prefix}-{stamp}.{extension}")


TOP_EXPORT_LIMIT = 1000
_GB = 1024 ** 3
_RISKY_PREFIXES = ("=", "+", "-", "@")
# XML 1.0 não aceita estes controles; openpyxl os rejeita no XLSX.
_ILLEGAL_XLSX_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _gb_value(size: int | float) -> float:
    return round(float(size) / _GB, 3)


def _csv_format() -> tuple[str, str]:
    """Separador de campos e decimal conforme o locale do Windows.

    Em pt-BR, por exemplo, o Excel espera ``;`` e ``,``. Em en-US, ``,`` e
    ``.``. O delimitador não é fixo para que o CSV abra corretamente em
    qualquer configuração regional.
    """
    decimal_point = str(QLocale.system().decimalPoint() or ".")
    delimiter = ""
    if os.name == "nt":
        try:
            import ctypes

            buffer = ctypes.create_unicode_buffer(8)
            if ctypes.windll.kernel32.GetLocaleInfoW(
                0x0400,  # LOCALE_USER_DEFAULT
                0x0000000C,  # LOCALE_SLIST
                buffer,
                len(buffer),
            ):
                delimiter = buffer.value
        except Exception:
            delimiter = ""
    if not delimiter:
        delimiter = ";" if decimal_point == "," else ","
    if delimiter == decimal_point:
        delimiter = ";" if decimal_point != ";" else ","
    return delimiter, decimal_point


def _decimal(value: float, places: int, decimal_point: str | None = None) -> str:
    """Decimal no separador regional, sem fixar ponto ou vírgula."""
    point = decimal_point or _csv_format()[1]
    text = f"{float(value):.{places}f}"
    return text if point == "." else text.replace(".", point)


def format_bytes_localized(value: int | float, decimals: int = 1) -> str:
    """Texto de tamanho com separador decimal regional, para abas XLSX."""
    text = _format_bytes(value, decimals)
    point = _csv_format()[1]
    return text if point == "." else text.replace(".", point)


def _atomic_temp_path(target: Path) -> Path:
    """Temporário no mesmo diretório, com a mesma extensão do destino."""
    token = uuid.uuid4().hex[:8]
    return target.with_name(
        f"{target.stem}.tmp-{os.getpid()}-{token}{target.suffix}"
    )


def _atomic_write(
    path: str | Path,
    writer: Callable[[Path], None],
    cancel: threading.Event | None = None,
) -> None:
    """Grava em temporário e só substitui o destino após sucesso."""
    target = Path(path)
    temp = _atomic_temp_path(target)
    try:
        writer(temp)
        _check_cancel(cancel)
        os.replace(temp, target)
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise


def sanitize_text(value: Any) -> Any:
    """Remove controles inválidos para XML/XLSX de textos exportados."""
    if not isinstance(value, str):
        return value
    return _ILLEGAL_XLSX_CHARS.sub("\uFFFD", value)


def safe_spreadsheet_text(value: Any) -> Any:
    """Neutraliza texto que planilhas possam interpretar como fórmula.

    Aplica-se apenas à saída; o modelo em memória mantém o nome original.
    O prefixo apostrofo é a forma documentada e testada para CSV.
    """
    value = sanitize_text(value)
    if not isinstance(value, str) or not value:
        return value
    if value[0] in "\t\r\n" or value.lstrip(" \t\r\n")[:1] in _RISKY_PREFIXES:
        return "'" + value
    return value


def _force_text_cells(ws) -> None:
    """Garante strings como texto e remove controles inválidos do XLSX."""
    for row in ws.iter_rows():
        for cell in row:
            if isinstance(cell.value, str):
                cleaned = sanitize_text(cell.value)
                if cleaned != cell.value:
                    cell.value = cleaned
                cell.data_type = "s"


def _append_safe(ws, values: list[Any]) -> None:
    """Adiciona uma linha sanitizando antes de o openpyxl validar o XML."""
    ws.append([sanitize_text(value) for value in values])


def item_rows(
    dirs: list[Node], files: list[Node], total: int
) -> list[dict[str, Any]]:
    total = max(1, total)
    rows: list[dict[str, Any]] = []
    for category, nodes in (("Diretório", dirs), ("Arquivo", files)):
        for rank, node in enumerate(nodes, 1):
            percent = node.size / total * 100.0 if total else 0.0
            rows.append(
                {
                    "categoria": category,
                    "ranking": rank,
                    "caminho": node.path,
                    "nome": node.name,
                    "bytes": node.size,
                    "size_gb": _gb_value(node.size),
                    "unit": "GB",
                    "formatado": format_bytes_localized(node.size),
                    "percentual": round(percent, 2),
                    "arquivos": node.files,
                    "pastas": node.dirs,
                    "modificado": format_datetime(node.mtime),
                    "autor": cached_file_author(node.path) or "—",
                    "proprietario": cached_file_owner(node.path) or "—",
                    "erro": node.error,
                }
            )
    return rows


def summary_payload(result: ScanResult) -> dict[str, Any]:
    return {
        "total_bytes": result.total_size,
        "total_formatado": format_bytes_localized(result.total_size),
        "arquivos": result.total_files,
        "pastas": result.total_dirs,
        "erros": result.errors,
        "duracao_s": round(result.elapsed, 3),
        "iniciado_em": format_datetime(result.started_at),
        "truncado": "Sim" if result.truncated else "Não",
        "raizes": [
            {
                "caminho": root.path,
                "nome": root.name,
                "bytes": root.size,
                "formatado": format_bytes_localized(root.size),
                "arquivos": root.files,
                "pastas": root.dirs,
                "autor": cached_file_author(root.path) or "—",
                "proprietario": cached_file_owner(root.path) or "—",
            }
            for root in result.roots
        ],
    }


def _check_cancel(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise TaskCancelled()


def _save_workbook_atomic(
    workbook,
    path: str | Path,
    cancel: threading.Event | None = None,
) -> None:
    def save(temp: Path) -> None:
        _check_cancel(cancel)
        workbook.save(str(temp))

    _atomic_write(path, save, cancel)


def _write_csv_file(
    result: ScanResult,
    dirs: list[Node],
    files: list[Node],
    target: Path,
    cancel: threading.Event | None = None,
) -> None:
    _check_cancel(cancel)
    with target.open("w", encoding="utf-8-sig", newline="") as handle:
        delimiter, decimal_point = _csv_format()
        writer = csv.writer(handle, delimiter=delimiter)
        writer.writerow(
            [
                "categoria",
                "ranking",
                "caminho",
                "nome",
                "tamanho_bytes",
                "tamanho_gb",
                "percentual",
                "arquivos",
                "pastas",
                "modificado",
                "autor",
                "proprietario",
                "erro",
                "unidade",
                "registro",
                "sugestao",
                "chave",
                "confianca",
                "economia_bytes",
                "economia_gb",
            ]
        )
        for row in item_rows(dirs, files, result.total_size):
            _check_cancel(cancel)
            values = [
                row["categoria"],
                row["ranking"],
                row["caminho"],
                row["nome"],
                row["bytes"],
                _decimal(row["size_gb"], 3, decimal_point),
                _decimal(row["percentual"], 2, decimal_point),
                row["arquivos"],
                row["pastas"],
                row["modificado"],
                row["autor"],
                row["proprietario"],
                row["erro"],
                row["unit"],
                "item",
                "",
                "",
                "",
                "",
                "",
            ]
            writer.writerow([safe_spreadsheet_text(value) for value in values])
        for suggestion in result.suggestions:
            for path in suggestion.paths:
                _check_cancel(cancel)
                values = [
                    "Sugestão",
                    "",
                    path,
                    Path(path).name,
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "GB",
                    "sugestao_path",
                    suggestion.title,
                    suggestion.key,
                    suggestion.confidence,
                    suggestion.savings,
                    _decimal(
                        _gb_value(suggestion.savings),
                        3,
                        decimal_point,
                    ),
                ]
                writer.writerow(
                    [safe_spreadsheet_text(value) for value in values]
                )


def write_csv(
    result: ScanResult,
    dirs: list[Node],
    files: list[Node],
    path: str,
    *,
    cancel: threading.Event | None = None,
) -> None:
    _atomic_write(
        path,
        lambda temp: _write_csv_file(
            result, dirs, files, temp, cancel
        ),
        cancel,
    )


def _style_header(ws, row: int, count: int) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill

    for column in range(1, count + 1):
        cell = ws.cell(row=row, column=column)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="008E9C")
        cell.alignment = Alignment(horizontal="center", vertical="center")


def _write_gain_sheet(
    workbook, history: list[dict[str, Any]] | None
) -> None:
    """Aba de ganho observado entre os dois snapshots mais recentes."""
    from openpyxl.styles import Alignment, Font

    sheet = workbook.create_sheet("Ganho verificado", 1)
    comparison = compare_snapshots(history or [])
    current = comparison.get("current") or {}
    previous = comparison.get("previous") or {}
    available = bool(comparison.get("available"))
    comparable = bool(comparison.get("comparable"))

    _append_safe(sheet, ["Ganho verificado", ""])
    sheet.merge_cells("A1:H1")
    sheet["A1"].font = Font(bold=True, size=14)
    _append_safe(sheet,
        [
            "Redução líquida observada entre os dois snapshots mais recentes; "
            "não é prova de exclusão. Movimentos, permissões e mudanças de "
            "raiz também alteram os totais."
        ]
    )
    sheet.merge_cells("A2:H2")
    sheet["A2"].alignment = Alignment(wrap_text=True, vertical="top")
    sheet.row_dimensions[2].height = 42
    _append_safe(sheet, [])
    _append_safe(sheet, ["Comparação", "", "Bytes"])
    _style_header(sheet, 4, 3)

    reason = str(comparison.get("reason", "") or "")
    if not available:
        reason = reason or "histórico insuficiente"
    before_total = int(previous.get("total_size", 0) or 0)
    after_total = int(current.get("total_size", 0) or 0)
    reclaimed = int(comparison.get("reclaimed", 0) or 0)
    increase = int(comparison.get("increase", 0) or 0)
    net_delta = abs(int(comparison.get("net_delta", 0) or 0))
    identified_safe = int(comparison.get("identified_safe", 0) or 0)
    identified_review = int(comparison.get("identified_review", 0) or 0)
    identified_total = int(comparison.get("identified_total", 0) or 0)
    summary_rows = [
        (
            "Snapshot anterior",
            format_datetime(previous.get("started_at")) if previous else "-",
            None,
        ),
        (
            "Snapshot atual",
            format_datetime(current.get("started_at")) if current else "-",
            None,
        ),
        ("Comparável", "Sim" if comparable else "Não", None),
        (
            "Observação",
            reason
            or "mesmas raízes e snapshots completos",
            None,
        ),
        ("Total antes", format_bytes_localized(before_total), before_total),
        ("Total depois", format_bytes_localized(after_total), after_total),
        (
            "Redução líquida observada",
            format_bytes_localized(reclaimed),
            reclaimed,
        ),
        (
            "Aumento líquido observado",
            format_bytes_localized(increase),
            increase,
        ),
        (
            "Variação líquida",
            format_bytes_localized(net_delta),
            net_delta,
        ),
        (
            "Economia identificada (segura)",
            format_bytes_localized(identified_safe),
            identified_safe,
        ),
        (
            "Economia identificada (revisão)",
            format_bytes_localized(identified_review),
            identified_review,
        ),
        (
            "Economia identificada (total)",
            format_bytes_localized(identified_total),
            identified_total,
        ),
        (
            "Snapshots no histórico",
            len(comparison.get("history", [])),
            None,
        ),
    ]
    for label, value, bytes_value in summary_rows:
        _append_safe(sheet, [label, value, bytes_value])
        if bytes_value is not None:
            sheet.cell(row=sheet.max_row, column=3).number_format = "#,##0"

    root_rows = comparison.get("roots", [])
    if root_rows:
        _append_safe(sheet, [])
        roots_title = sheet.max_row + 1
        _append_safe(sheet, ["Por raiz", ""])
        sheet.cell(row=roots_title, column=1).font = Font(bold=True)
        headers = [
            "Caminho",
            "Antes",
            "Depois",
            "Redução observada",
            "Aumento observado",
            "Δ arquivos",
            "Δ pastas",
            "Situação",
            "Antes (bytes)",
            "Depois (bytes)",
            "Redução (bytes)",
            "Aumento (bytes)",
        ]
        _append_safe(sheet, headers)
        _style_header(sheet, sheet.max_row, len(headers))
        for row in root_rows:
            _append_safe(
                sheet,
                [
                    row.get("path", ""),
                    format_bytes_localized(row.get("before_size", 0)),
                    format_bytes_localized(row.get("after_size", 0)),
                    format_bytes_localized(row.get("reclaimed", 0)),
                    format_bytes_localized(row.get("increase", 0)),
                    int(row.get("file_delta", 0)),
                    int(row.get("dir_delta", 0)),
                    row.get("status", ""),
                    int(row.get("before_size", 0) or 0),
                    int(row.get("after_size", 0) or 0),
                    int(row.get("reclaimed", 0) or 0),
                    int(row.get("increase", 0) or 0),
                ],
            )
            for column in range(9, 13):
                sheet.cell(
                    row=sheet.max_row, column=column
                ).number_format = "#,##0"

    history_rows = comparison.get("history", [])
    if history_rows:
        _append_safe(sheet, [])
        history_title = sheet.max_row + 1
        _append_safe(sheet, ["Histórico de snapshots", ""])
        sheet.cell(row=history_title, column=1).font = Font(bold=True)
        history_headers = [
            "Data",
            "Total",
            "Arquivos",
            "Pastas",
            "Economia segura",
            "Economia em revisão",
            "Entradas do índice",
            "Truncado",
            "Total (bytes)",
            "Economia segura (bytes)",
            "Economia em revisão (bytes)",
        ]
        _append_safe(sheet, history_headers)
        _style_header(sheet, sheet.max_row, len(history_headers))
        for entry in history_rows:
            _append_safe(
                sheet,
                [
                    format_datetime(entry.get("started_at")),
                    format_bytes_localized(entry.get("total_size", 0)),
                    int(entry.get("total_files", 0)),
                    int(entry.get("total_dirs", 0)),
                    format_bytes_localized(entry.get("safe_savings", 0)),
                    format_bytes_localized(entry.get("review_savings", 0)),
                    int(entry.get("index_entries", 0)),
                    "Sim" if entry.get("truncated") else "Não",
                    int(entry.get("total_size", 0) or 0),
                    int(entry.get("safe_savings", 0) or 0),
                    int(entry.get("review_savings", 0) or 0),
                ],
            )
            for column in range(9, 12):
                sheet.cell(
                    row=sheet.max_row, column=column
                ).number_format = "#,##0"
    else:
        _append_safe(sheet, [])
        _append_safe(sheet,
            [
                "Ainda não há snapshots publicados. O histórico começa após "
                "a primeira análise concluída."
            ]
        )

    for column, width in (
        ("A", 44),
        ("B", 22),
        ("C", 18),
        ("D", 18),
        ("E", 18),
        ("F", 14),
        ("G", 14),
        ("H", 22),
        ("I", 18),
        ("J", 18),
        ("K", 18),
        ("L", 18),
    ):
        sheet.column_dimensions[column].width = width
    sheet.freeze_panes = "A2"
    _force_text_cells(sheet)


def write_xlsx(
    result: ScanResult,
    dirs: list[Node],
    files: list[Node],
    path: str,
    history: list[dict[str, Any]] | None = None,
    *,
    cancel: threading.Event | None = None,
) -> None:
    _check_cancel(cancel)
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font

    workbook = Workbook()

    summary = workbook.active
    summary.title = "Resumo"
    payload = summary_payload(result)
    _append_safe(summary, [APP_NAME, ""])
    summary.merge_cells("A1:B1")
    summary["A1"].font = Font(bold=True, size=14)
    _append_safe(summary,
        ["Exportado em", datetime.now().strftime("%d/%m/%Y %H:%M")]
    )
    _append_safe(summary, [])
    _append_safe(summary, ["Métrica", "Valor"])
    _style_header(summary, 4, 2)
    for label, value in (
        ("Espaço analisado", payload.get("total_formatado", "")),
        ("Total em bytes", payload.get("total_bytes", 0)),
        ("Arquivos", payload.get("arquivos", 0)),
        ("Pastas", payload.get("pastas", 0)),
        ("Avisos", payload.get("erros", 0)),
        ("Duração (s)", payload.get("duracao_s", 0)),
        ("Início", payload.get("iniciado_em", "")),
        ("Varredura limitada", payload.get("truncado", "Não")),
    ):
        _append_safe(summary, [label, value])
    _append_safe(summary, [])
    roots_row = summary.max_row + 1
    _append_safe(summary, ["Raízes", ""])
    summary.cell(row=roots_row, column=1).font = Font(bold=True)
    _append_safe(summary,
        [
            "Caminho",
            "Nome",
            "Tamanho",
            "Bytes",
            "Arquivos",
            "Pastas",
            "Autor",
            "Proprietário",
        ]
    )
    _style_header(summary, roots_row + 1, 8)
    for root in payload.get("raizes", []):
        _append_safe(summary,
            [
                root["caminho"],
                root["nome"],
                root["formatado"],
                root["bytes"],
                root["arquivos"],
                root["pastas"],
                root["autor"],
                root["proprietario"],
            ]
        )
    _force_text_cells(summary)
    for column, width in (
        ("A", 52),
        ("B", 24),
        ("C", 16),
        ("D", 16),
        ("E", 12),
        ("F", 12),
        ("G", 26),
        ("H", 26),
    ):
        summary.column_dimensions[column].width = width
    summary.freeze_panes = "A2"

    _write_gain_sheet(workbook, history)

    top = workbook.create_sheet("Top 1000")
    headers = [
        "Categoria",
        "Ranking",
        "Caminho completo",
        "Nome",
        "Bytes",
        "Tamanho (GB)",
        "Percentual",
        "Arquivos",
        "Pastas",
        "Modificado",
        "Autor",
        "Proprietário",
        "Erro",
        "Unidade",
    ]
    _append_safe(top, headers)
    _style_header(top, 1, len(headers))
    for row in item_rows(dirs, files, result.total_size):
        _append_safe(top,
            [
                row["categoria"],
                row["ranking"],
                row["caminho"],
                row["nome"],
                row["bytes"],
                row["size_gb"],
                row["percentual"],
                row["arquivos"],
                row["pastas"],
                row["modificado"],
                row["autor"],
                row["proprietario"],
                row["erro"],
                row["unit"],
            ]
        )
    _force_text_cells(top)
    for column, width in (
        ("A", 12),
        ("B", 9),
        ("C", 70),
        ("D", 30),
        ("E", 14),
        ("F", 14),
        ("G", 11),
        ("H", 10),
        ("I", 10),
        ("J", 18),
        ("K", 26),
        ("L", 26),
        ("M", 30),
        ("N", 9),
    ):
        top.column_dimensions[column].width = width
    for cell in top["E"][1:]:
        cell.number_format = "#,##0"
    for cell in top["F"][1:]:
        cell.number_format = "0.000"
    for cell in top["G"][1:]:
        cell.number_format = '0.00"%"'
    top.freeze_panes = "A2"
    if top.max_row > 1:
        top.auto_filter.ref = f"A1:N{top.max_row}"

    suggestions = workbook.create_sheet("Sugestões")
    sug_headers = [
        "Chave",
        "Título",
        "Descrição",
        "Economia (GB)",
        "Economia (bytes)",
        "Quantidade",
        "Confiança",
        "Nota",
        "Qtde. de caminhos",
    ]
    _append_safe(suggestions, sug_headers)
    _style_header(suggestions, 1, len(sug_headers))
    for suggestion in result.suggestions:
        _append_safe(suggestions,
            [
                suggestion.key,
                suggestion.title,
                suggestion.description,
                _gb_value(suggestion.savings),
                suggestion.savings,
                suggestion.count,
                suggestion.confidence,
                suggestion.note,
                len(suggestion.paths),
            ]
        )
    _force_text_cells(suggestions)
    for column, width in (
        ("A", 20),
        ("B", 34),
        ("C", 48),
        ("D", 15),
        ("E", 18),
        ("F", 12),
        ("G", 12),
        ("H", 34),
        ("I", 18),
    ):
        suggestions.column_dimensions[column].width = width
    for cell in suggestions["D"][1:]:
        cell.number_format = "0.000"
    for cell in suggestions["E"][1:]:
        cell.number_format = "#,##0"
    for row in suggestions.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
    suggestions.freeze_panes = "A2"

    paths = workbook.create_sheet("Caminhos das sugestões")
    path_headers = [
        "Chave",
        "Título",
        "Confiança",
        "Economia (bytes)",
        "Economia (GB)",
        "Caminho",
    ]
    _append_safe(paths, path_headers)
    _style_header(paths, 1, len(path_headers))
    for suggestion in result.suggestions:
        for path_value in suggestion.paths:
            _append_safe(paths,
                [
                    suggestion.key,
                    suggestion.title,
                    suggestion.confidence,
                    suggestion.savings,
                    _gb_value(suggestion.savings),
                    path_value,
                ]
            )
    _force_text_cells(paths)
    for column, width in (
        ("A", 20),
        ("B", 34),
        ("C", 12),
        ("D", 18),
        ("E", 15),
        ("F", 80),
    ):
        paths.column_dimensions[column].width = width
    for cell in paths["D"][1:]:
        cell.number_format = "#,##0"
    for cell in paths["E"][1:]:
        cell.number_format = "0.000"
    for row in paths.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=False)
    paths.freeze_panes = "A2"

    _check_cancel(cancel)
    _save_workbook_atomic(workbook, path, cancel)


def write_xlsb(
    result: ScanResult,
    dirs: list[Node],
    files: list[Node],
    path: str,
    history: list[dict[str, Any]] | None = None,
    *,
    cancel: threading.Event | None = None,
) -> None:
    _check_cancel(cancel)
    temp_dir = Path(tempfile.mkdtemp(prefix="diskpilot-xlsb-"))
    (temp_dir / ".diskpilot-owner").write_text(
        str(os.getpid()), encoding="utf-8"
    )
    temp_xlsx = temp_dir / "export.xlsx"
    target = Path(path).resolve()
    temp_target = _atomic_temp_path(target)
    try:
        write_xlsx(
            result, dirs, files, str(temp_xlsx), history, cancel=cancel
        )
        _check_cancel(cancel)
        import pythoncom
        import win32com.client as win32

        # O Excel é automação COM: inicializar e finalizar na mesma thread
        # evita RPC_E_WRONG_THREAD em diálogos/exportações seguintes.
        pythoncom.CoInitialize()
        try:
            excel = win32.DispatchEx("Excel.Application")
            try:
                excel.Visible = False
                excel.DisplayAlerts = False
                book = excel.Workbooks.Open(str(temp_xlsx))
                try:
                    book.SaveAs(str(temp_target), FileFormat=50)
                finally:
                    book.Close(False)
            finally:
                excel.Quit()
        finally:
            pythoncom.CoUninitialize()
        _check_cancel(cancel)
        os.replace(temp_target, target)
    except BaseException:
        try:
            temp_target.unlink()
        except OSError:
            pass
        raise
    finally:
        try:
            shutil.rmtree(temp_dir)
        except OSError as exc:
            logger.warning(
                "temporário da exportação não removido: %s (%s)",
                temp_dir,
                exc,
            )
