"""
Parsers de estados de cuenta (CSV / TSV) para bancos venezolanos.

Extensible a nuevos bancos agregando una función parser al diccionario `BANK_PARSERS`.
Detecta montos en formato venezolano (`1.234,56`) o estándar (`1234.56`), fechas
`dd/mm/yyyy` o `yyyy-mm-dd`, y clasifica el canal (`PAGO_MOVIL`, `TRANSFER`, `CARD_POS`,
`FEE`, `OTHER`) a partir de la descripción.
"""

import csv
import hashlib
import io
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional
from zoneinfo import ZoneInfo


CARACAS_TZ = ZoneInfo("America/Caracas")


@dataclass
class ParsedBankMovement:
    external_id: str
    occurred_at: datetime
    direction: str          # IN | OUT
    amount: float
    currency: str
    channel: str            # PAGO_MOVIL | TRANSFER | CARD_POS | FEE | OTHER
    description: str
    reference: Optional[str] = None
    counterparty: Optional[str] = None
    raw_payload: Optional[dict] = None


def parse_ve_amount(raw: str) -> Optional[float]:
    if raw is None:
        return None
    s = str(raw).strip().replace("Bs.", "").replace("Bs", "").replace("VES", "").replace(" ", "")
    if not s or s in {"-", "--"}:
        return None
    sign = -1.0 if s.startswith("-") else 1.0
    s = s.lstrip("+-")
    # Venezuelan format: 1.234.567,89
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return sign * float(s)
    except ValueError:
        return None


def parse_ve_date(raw: str) -> Optional[datetime]:
    s = (raw or "").strip()
    if not s:
        return None
    for fmt in (
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%d/%m/%Y",
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%Y",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d",
    ):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.replace(tzinfo=CARACAS_TZ).astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def detect_channel(description: str) -> str:
    d = (description or "").upper()
    if any(k in d for k in ("PAGO MOVIL", "PAGOMOVIL", "PAGO MÓVIL", "PM ", "P2P", "C2P", "T-PAGO")):
        return "PAGO_MOVIL"
    if any(k in d for k in ("POS", "PUNTO DE VENTA", "TDD", "TDC", "TARJETA", "COMPRA ", "MAESTRO", "DEBITO COMPRA")):
        return "CARD_POS"
    if any(k in d for k in ("COMISION", "COMISIÓN", "MANTENIMIENTO", "ITF", "IGTF")):
        return "FEE"
    if any(k in d for k in ("TRANSF", "TRANSFERENCIA", "ABONO", "CREDITO", "CRÉDITO", "DEBITO", "DÉBITO")):
        return "TRANSFER"
    return "OTHER"


def _make_external_id(provider: str, occurred_at: datetime, ref: Optional[str], amount: float, direction: str, desc: str) -> str:
    if ref and ref.strip() and ref.strip() not in {"0", "000000"}:
        return f"{provider.lower()}:{ref.strip()}:{direction}:{amount:.2f}"
    raw = f"{provider.lower()}|{occurred_at.strftime('%Y-%m-%d')}|{direction}|{amount:.2f}|{desc.strip()[:60]}"
    return f"{provider.lower()}:h:{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:20]}"


def _normalize_header(h: str) -> str:
    s = (h or "").strip().lower()
    for a, b in (("á", "a"), ("é", "e"), ("í", "i"), ("ó", "o"), ("ú", "u")):
        s = s.replace(a, b)
    return re.sub(r"\s+", " ", s)


def _parse_generic_ve_csv(provider: str, content: str, currency: str = "VES") -> list[ParsedBankMovement]:
    """
    Parser flexible para CSV/TSV exportados por Banesco Online y BDVenlínea.
    Acepta tanto una columna única de 'Monto' (con signo) como columnas separadas 'Débito'/'Crédito'.
    """
    cleaned = content.lstrip("\ufeff").strip()
    if not cleaned:
        return []

    # Detectar delimitador (';', '\t', o ',')
    first_lines = "\n".join(cleaned.splitlines()[:5])
    delimiter = ";" if first_lines.count(";") >= first_lines.count(",") else ","
    if first_lines.count("\t") > max(first_lines.count(";"), first_lines.count(",")):
        delimiter = "\t"

    reader = csv.reader(io.StringIO(cleaned), delimiter=delimiter)
    rows = [r for r in reader if any(cell.strip() for cell in r)]
    if not rows:
        return []

    # Ubicar la fila de encabezados (los bancos a veces ponen 2-5 líneas de metadata arriba)
    header_idx = 0
    for idx, r in enumerate(rows[:10]):
        joined = " ".join(_normalize_header(c) for c in r)
        if "fecha" in joined and any(k in joined for k in ("monto", "debito", "credito", "cargo", "abono", "descripcion", "concepto")):
            header_idx = idx
            break

    headers = [_normalize_header(c) for c in rows[header_idx]]

    def find_col(*names: str) -> Optional[int]:
        for i, h in enumerate(headers):
            if any(n in h for n in names):
                return i
        return None

    col_date = find_col("fecha")
    col_ref = find_col("referencia", "ref", "documento", "operacion")
    col_desc = find_col("descripcion", "concepto", "detalle", "movimiento")
    col_amount = find_col("monto", "importe")
    col_debit = find_col("debito", "cargo", "retiro", "egreso")
    col_credit = find_col("credito", "abono", "deposito", "ingreso")

    results: list[ParsedBankMovement] = []
    for row in rows[header_idx + 1 :]:
        if col_date is None or col_date >= len(row):
            continue
        occurred_at = parse_ve_date(row[col_date])
        if occurred_at is None:
            continue

        desc = row[col_desc].strip() if col_desc is not None and col_desc < len(row) else ""
        ref = row[col_ref].strip() if col_ref is not None and col_ref < len(row) else None

        direction: Optional[str] = None
        amount: Optional[float] = None

        if col_debit is not None or col_credit is not None:
            deb = parse_ve_amount(row[col_debit]) if col_debit is not None and col_debit < len(row) else None
            cred = parse_ve_amount(row[col_credit]) if col_credit is not None and col_credit < len(row) else None
            if deb and abs(deb) > 0:
                direction = "OUT"
                amount = abs(deb)
            elif cred and abs(cred) > 0:
                direction = "IN"
                amount = abs(cred)
        elif col_amount is not None and col_amount < len(row):
            val = parse_ve_amount(row[col_amount])
            if val is not None and val != 0:
                direction = "OUT" if val < 0 else "IN"
                amount = abs(val)

        if direction is None or amount is None or amount <= 0:
            continue

        channel = detect_channel(desc)
        ext_id = _make_external_id(provider, occurred_at, ref, amount, direction, desc)
        results.append(
            ParsedBankMovement(
                external_id=ext_id,
                occurred_at=occurred_at,
                direction=direction,
                amount=amount,
                currency=currency,
                channel=channel,
                description=desc,
                reference=ref or None,
                raw_payload={"row": row},
            )
        )
    return results


def parse_banesco_csv(content: str, currency: str = "VES") -> list[ParsedBankMovement]:
    return _parse_generic_ve_csv("BANESCO", content, currency=currency)


def parse_bdv_csv(content: str, currency: str = "VES") -> list[ParsedBankMovement]:
    return _parse_generic_ve_csv("BDV", content, currency=currency)


BANK_PARSERS: dict[str, Callable[[str, str], list[ParsedBankMovement]]] = {
    "BANESCO": parse_banesco_csv,
    "BDV": parse_bdv_csv,
}


def parse_bank_statement(provider: str, content: str, currency: str = "VES") -> list[ParsedBankMovement]:
    fn = BANK_PARSERS.get(provider.upper(), lambda c, cur: _parse_generic_ve_csv(provider.upper(), c, cur))
    return fn(content, currency)
