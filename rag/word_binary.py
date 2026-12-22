"""Extract the main story from a Word 97–2003 document according to MS-DOC."""

import re
import struct
from io import BytesIO

import olefile


def u16(data, offset):
    return struct.unpack_from("<H", data, offset)[0]


def u32(data, offset):
    return struct.unpack_from("<I", data, offset)[0]


def extract_doc(data):
    with olefile.OleFileIO(BytesIO(data)) as container:
        word = container.openstream("WordDocument").read()
        if u16(word, 0) != 0xA5EC or u16(word, 2) < 0x00C1:
            raise ValueError("Поддерживается бинарный формат Word 97–2003")
        flags = u16(word, 10)
        if flags & 0x8100:
            raise ValueError("Документ Word защищён паролем")
        table = container.openstream("1Table" if flags & 0x0200 else "0Table").read()

    rglw = 34 + 2 * u16(word, 32)
    if u16(word, rglw) < 4:
        raise ValueError("Неполная структура FibRgLw")
    main_length = u32(word, rglw + 2 + 3 * 4)
    pairs = rglw + 2 + 4 * u16(word, rglw)
    if u16(word, pairs) <= 33:
        raise ValueError("В документе Word отсутствует таблица текстовых фрагментов")
    clx_start, clx_size = struct.unpack_from("<II", word, pairs + 2 + 33 * 8)
    clx = table[clx_start:clx_start + clx_size]
    offset = 0
    while offset < len(clx) and clx[offset] == 1:
        offset += 3 + u16(clx, offset + 1)
    if offset >= len(clx) or clx[offset] != 2:
        raise ValueError("В документе Word отсутствует структура Pcdt")
    plc_size = u32(clx, offset + 1)
    plc = clx[offset + 5:offset + 5 + plc_size]
    count, remainder = divmod(plc_size - 4, 12)
    if len(plc) != plc_size or remainder or count < 0:
        raise ValueError("Повреждён список текстовых фрагментов Word")

    result = []
    positions = struct.unpack_from(f"<{count + 1}I", plc)
    if positions[0] != 0 or positions[-1] < main_length or sorted(positions) != list(positions):
        raise ValueError("Повреждены позиции текста Word")
    for index, (start, end) in enumerate(zip(positions, positions[1:])):
        if start >= main_length:
            break
        length = min(end, main_length) - start
        fc = u32(plc, 4 * (count + 1) + 8 * index + 2)
        compressed = bool(fc & 0x40000000)
        address = fc & 0x3FFFFFFF
        if compressed:
            address //= 2
        size = length if compressed else 2 * length
        segment = word[address:address + size]
        if len(segment) != size:
            raise ValueError("Текстовый фрагмент выходит за границы документа Word")
        result.append(segment.decode("cp1252" if compressed else "utf-16-le", errors="replace"))
    text = "".join(result)
    # Keep displayed field results, line breaks and cell boundaries.
    text = re.sub(r"\x13[^\x13\x14\x15]*\x14", "", text)
    text = re.sub(r"\x13[^\x13\x15]*\x15", "", text)
    text = text.replace("\x07", " | ").replace("\r", "\n").replace("\x0b", "\n").replace("\x0c", "\n")
    return re.sub(r"[\x00-\x08\x0e-\x1f]", "", text)
