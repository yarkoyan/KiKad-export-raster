import os
import re
import struct
import subprocess
import sys
import shutil
import traceback
import zlib
import xml.etree.ElementTree as ET

import pcbnew
import wx


# =============================================================================
# CONFIG
# =============================================================================

SVG_DPI = 96.0

# Поріг для визначення меж фактичного вмісту шару
CONTENT_CUTOFF = 250

# DPI presets
# step_mm = 25.4 / dpi
DPI_PRESETS = [
    (254,  0.1000),
    (508,  0.0500),
    (635,  0.0400),
    (1016, 0.0250),
    (1270, 0.0200),
    (2032, 0.0125),
    (2540, 0.0100),
]


# =============================================================================
# HELPERS
# =============================================================================

def format_mm(value):
    text = f"{value:.4f}"
    return text.rstrip("0").rstrip(".")


def svg_length_to_inches(value):
    if not value:
        return None

    match = re.match(
        r"^\s*"
        r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)"
        r"\s*(px|mm|cm|in|pt|pc)?\s*$",
        value,
    )

    if not match:
        return None

    number = float(match.group(1))
    unit = (match.group(2) or "px").lower()

    if unit == "in":
        return number

    if unit == "mm":
        return number / 25.4

    if unit == "cm":
        return number / 2.54

    if unit == "pt":
        return number / 72.0

    if unit == "pc":
        return number / 6.0

    return number / SVG_DPI


def get_svg_size_inches(svg_path):
    try:
        root = ET.parse(svg_path).getroot()

        width = svg_length_to_inches(
            root.attrib.get("width")
        )

        height = svg_length_to_inches(
            root.attrib.get("height")
        )

        if (
            width is not None
            and height is not None
            and width > 0
            and height > 0
        ):
            return width, height

    except Exception as exc:
        raise RuntimeError(
            f"Не вдалося прочитати SVG:\n{exc}"
        )

    raise RuntimeError(
        "SVG не містить коректних width/height."
    )



def expand_svg_canvas(svg_path, margin_mm):
    """
    Розширює фізичний canvas SVG симетрично на margin_mm
    з кожного боку, не масштабуючи геометрію.

    Використовується для режиму Edge.Cuts, щоб SVG і
    фінальний растр мали однаковий фізичний відступ.
    """
    if margin_mm <= 0:
        return

    try:
        tree = ET.parse(svg_path)
        root = tree.getroot()

        width_in = svg_length_to_inches(
            root.attrib.get("width")
        )
        height_in = svg_length_to_inches(
            root.attrib.get("height")
        )

        if (
            width_in is None
            or height_in is None
            or width_in <= 0
            or height_in <= 0
        ):
            raise RuntimeError(
                "SVG не містить коректних width/height."
            )

        width_mm = width_in * 25.4
        height_mm = height_in * 25.4

        view_box_text = root.attrib.get("viewBox")

        if not view_box_text:
            raise RuntimeError(
                "SVG не містить viewBox; неможливо "
                "додати симетричний відступ без "
                "масштабування геометрії."
            )

        parts = view_box_text.replace(",", " ").split()

        if len(parts) != 4:
            raise RuntimeError(
                "SVG містить некоректний viewBox."
            )

        vb_x, vb_y, vb_w, vb_h = map(float, parts)

        if vb_w <= 0 or vb_h <= 0:
            raise RuntimeError(
                "SVG містить некоректний viewBox."
            )

        margin_vb_x = margin_mm * vb_w / width_mm
        margin_vb_y = margin_mm * vb_h / height_mm

        root.set(
            "viewBox",
            (
                f"{vb_x - margin_vb_x:.12g} "
                f"{vb_y - margin_vb_y:.12g} "
                f"{vb_w + 2.0 * margin_vb_x:.12g} "
                f"{vb_h + 2.0 * margin_vb_y:.12g}"
            ),
        )

        root.set(
            "width",
            f"{width_mm + 2.0 * margin_mm:.6f}mm",
        )
        root.set(
            "height",
            f"{height_mm + 2.0 * margin_mm:.6f}mm",
        )

        # Зберігаємо default SVG namespace без ns0: prefix,
        # якщо namespace присутній у вихідному файлі.
        if root.tag.startswith("{"):
            namespace = root.tag[1:].split("}", 1)[0]
            ET.register_namespace("", namespace)

        ET.register_namespace(
            "xlink",
            "http://www.w3.org/1999/xlink",
        )

        tree.write(
            svg_path,
            encoding="utf-8",
            xml_declaration=True,
        )

    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(
            "Не вдалося додати відступ до SVG:\n"
            f"{exc}"
        )

def set_png_dpi(filename, dpi):
    with open(filename, "rb") as file:
        data = file.read()

    signature = b"\x89PNG\r\n\x1a\n"

    if not data.startswith(signature):
        raise RuntimeError(
            "Файл не є коректним PNG."
        )

    pixels_per_meter = int(
        round(float(dpi) / 0.0254)
    )

    phys_data = struct.pack(
        ">IIB",
        pixels_per_meter,
        pixels_per_meter,
        1,
    )

    chunk_type = b"pHYs"

    crc = zlib.crc32(
        chunk_type + phys_data
    ) & 0xFFFFFFFF

    phys_chunk = (
        struct.pack(
            ">I",
            len(phys_data),
        )
        + chunk_type
        + phys_data
        + struct.pack(
            ">I",
            crc,
        )
    )

    result = bytearray(signature)

    pos = len(signature)
    inserted = False

    while pos < len(data):

        if pos + 12 > len(data):
            raise RuntimeError(
                "Пошкоджена структура PNG."
            )

        length = struct.unpack(
            ">I",
            data[pos:pos + 4],
        )[0]

        chunk_name = data[
            pos + 4:pos + 8
        ]

        chunk_end = (
            pos + 12 + length
        )

        if chunk_end > len(data):
            raise RuntimeError(
                "Пошкоджена структура PNG."
            )

        # Не копіюємо старий pHYs
        if chunk_name != b"pHYs":
            result.extend(
                data[pos:chunk_end]
            )

        # Вставляємо новий pHYs після IHDR
        if (
            chunk_name == b"IHDR"
            and not inserted
        ):
            result.extend(
                phys_chunk
            )
            inserted = True

        pos = chunk_end

    with open(filename, "wb") as file:
        file.write(result)


def replace_image_rgb(image, new_data):
    buffer_obj = image.GetDataBuffer()
    view = memoryview(buffer_obj)

    try:
        if len(view) != len(new_data):
            raise RuntimeError(
                "Невідповідність розміру RGB buffer."
            )

        view[:] = new_data

    finally:
        view.release()


def gray_to_rgb(gray_data):
    result = bytearray(
        len(gray_data) * 3
    )

    result[0::3] = gray_data
    result[1::3] = gray_data
    result[2::3] = gray_data

    return result


def find_black_bbox(
    mask_data,
    width,
    height,
):
    """
    mask_data:
        0   = чорний / контент
        255 = білий / фон
    """

    min_x = width
    min_y = height
    max_x = -1
    max_y = -1

    for y in range(height):

        start = y * width
        end = start + width

        row = mask_data[
            start:end
        ]

        first = row.find(
            b"\x00"
        )

        if first == -1:
            continue

        last = row.rfind(
            b"\x00"
        )

        if first < min_x:
            min_x = first

        if last > max_x:
            max_x = last

        if y < min_y:
            min_y = y

        max_y = y

    if max_x < min_x:
        return None

    return (
        min_x,
        min_y,
        max_x,
        max_y,
    )


def process_image(
    image,
    make_binary,
    threshold,
    invert_output,
):
    """
    Обробка SVG від KiCad:

    1. RGB -> grayscale
    2. Alpha -> білий фон
    3. Визначення bbox
    4. Опційний binary threshold
    5. Опційний invert
    """

    width = image.GetWidth()
    height = image.GetHeight()

    gray_image = (
        image.ConvertToGreyscale()
    )

    if not gray_image.IsOk():
        raise RuntimeError(
            "Не вдалося перетворити "
            "зображення у grayscale."
        )

    # Після ConvertToGreyscale:
    # R == G == B
    gray_rgb = bytes(
        gray_image.GetDataBuffer()
    )[0::3]

    # Композитимо alpha на білий фон
    if image.HasAlpha():

        alpha = bytes(
            image.GetAlphaBuffer()
        )

        gray = bytes(
            (
                g * a
                + 255 * (255 - a)
                + 127
            ) // 255
            for g, a in zip(
                gray_rgb,
                alpha,
            )
        )

    else:
        gray = gray_rgb

    # -------------------------------------------------------------------------
    # BBOX
    # -------------------------------------------------------------------------

    crop_table = bytes(
        0
        if value < CONTENT_CUTOFF
        else 255
        for value in range(256)
    )

    crop_mask = gray.translate(
        crop_table
    )

    bbox = find_black_bbox(
        crop_mask,
        width,
        height,
    )

    # -------------------------------------------------------------------------
    # Binary
    # -------------------------------------------------------------------------

    if make_binary:

        threshold_table = bytes(
            0
            if value < threshold
            else 255
            for value in range(256)
        )

        gray = gray.translate(
            threshold_table
        )

    # -------------------------------------------------------------------------
    # Invert
    # -------------------------------------------------------------------------

    if invert_output:

        invert_table = bytes(
            255 - value
            for value in range(256)
        )

        gray = gray.translate(
            invert_table
        )

    rgb_output = gray_to_rgb(
        gray
    )

    replace_image_rgb(
        image,
        rgb_output,
    )

    if image.HasAlpha():
        image.ClearAlpha()

    return image, bbox



def crop_to_content(
    image,
    bbox,
    margin_px,
    background_value=255,
):
    """
    Обрізає зображення по фактичному контенту та додає
    симетричний відступ. Відступ може виходити за межі
    вихідного bitmap — у такому випадку додається фон.
    """
    if bbox is None:
        raise RuntimeError(
            "На вибраних шарах "
            "не знайдено графіки."
        )

    min_x, min_y, max_x, max_y = bbox

    desired_min_x = min_x - margin_px
    desired_min_y = min_y - margin_px
    desired_max_x = max_x + margin_px
    desired_max_y = max_y + margin_px

    output_width = (
        desired_max_x - desired_min_x + 1
    )
    output_height = (
        desired_max_y - desired_min_y + 1
    )

    if output_width <= 0 or output_height <= 0:
        raise RuntimeError(
            "Некоректний розмір області обрізки."
        )

    background_value = max(
        0,
        min(255, int(background_value)),
    )

    output_data = bytearray(
        [background_value]
        * (output_width * output_height * 3)
    )

    source_width = image.GetWidth()
    source_height = image.GetHeight()
    source_data = bytes(
        image.GetDataBuffer()
    )

    source_left = max(
        0,
        desired_min_x,
    )
    source_top = max(
        0,
        desired_min_y,
    )
    source_right = min(
        source_width - 1,
        desired_max_x,
    )
    source_bottom = min(
        source_height - 1,
        desired_max_y,
    )

    if (
        source_left <= source_right
        and source_top <= source_bottom
    ):
        copy_width = (
            source_right - source_left + 1
        )
        copy_bytes = copy_width * 3

        destination_x = (
            source_left - desired_min_x
        )

        for source_y in range(
            source_top,
            source_bottom + 1,
        ):
            destination_y = (
                source_y - desired_min_y
            )

            source_start = (
                (
                    source_y * source_width
                    + source_left
                )
                * 3
            )

            destination_start = (
                (
                    destination_y * output_width
                    + destination_x
                )
                * 3
            )

            output_data[
                destination_start:
                destination_start + copy_bytes
            ] = source_data[
                source_start:
                source_start + copy_bytes
            ]

    result = wx.Image(
        output_width,
        output_height,
    )

    if not result.IsOk():
        raise RuntimeError(
            "Не вдалося створити зображення "
            "після обрізки."
        )

    replace_image_rgb(
        result,
        output_data,
    )

    return result


# =============================================================================
# DIALOG
# =============================================================================

class ExportRasterDialog(wx.Dialog):

    def __init__(
        self,
        parent,
        board_path,
    ):
        super().__init__(
            parent,
            title=(
                "Експорт шару "
                "для лазерної засвітки"
            ),
        )

        self.board_path = os.path.abspath(
            board_path
        )

        board = pcbnew.GetBoard()

        self.layer_names = []

        for layer_id in range(
            pcbnew.PCB_LAYER_ID_COUNT
        ):

            if board.IsLayerEnabled(
                layer_id
            ):

                self.layer_names.append(
                    board.GetLayerName(
                        layer_id
                    )
                )

        # ---------------------------------------------------------------------
        # Drill options
        # ---------------------------------------------------------------------

        self.drill_shape_options = [
            (
                "Не відмальовувати отвори",
                0,
            ),
            (
                "Малі мітки отворів",
                1,
            ),
            (
                "Отвори фактичного розміру",
                2,
            ),
        ]

        self._drawing_sheet_preference = True

        self.InitUI()

        self.Centre()

    # =========================================================================
    # UI
    # =========================================================================

    def InitUI(self):

        panel = wx.Panel(self)

        main = wx.BoxSizer(
            wx.VERTICAL
        )

        # =====================================================================
        # LAYERS / RESOLUTION
        # =====================================================================

        resolution_box = wx.StaticBoxSizer(
            wx.VERTICAL,
            panel,
            "Шари і роздільна здатність",
        )

        resolution_box.Add(
            wx.StaticText(
                panel,
                label="Шари для експорту:",
            ),
            flag=wx.LEFT | wx.TOP,
            border=8,
        )

        self.layer_chooser = (
            wx.CheckListBox(
                panel,
                choices=self.layer_names,
            )
        )

        # ---------------------------------------------------------------------
        # Defaults:
        # B.Cu + Edge.Cuts
        # ---------------------------------------------------------------------

        for index, layer_name in enumerate(
            self.layer_names
        ):

            if layer_name in (
                "B.Cu",
                "Edge.Cuts",
            ):
                self.layer_chooser.Check(
                    index,
                    True,
                )

        # Якщо з якихось причин B.Cu / Edge.Cuts
        # відсутні, залишаємо перший шар вибраним.
        if (
            self.layer_chooser.GetCheckedItems()
            == ()
            and self.layer_names
        ):
            self.layer_chooser.Check(
                0,
                True,
            )

        layer_height = min(
            max(
                4,
                len(self.layer_names),
            ),
            8,
        )

        layer_item_height = (
            self.layer_chooser.GetCharHeight()
        )

        layer_box_height = (
            layer_height
            * layer_item_height
            + 12
        )

        self.layer_chooser.SetMinSize(
            wx.Size(
                -1,
                layer_box_height,
            )
        )

        resolution_box.Add(
            self.layer_chooser,
            flag=(
                wx.EXPAND
                | wx.LEFT
                | wx.RIGHT
                | wx.BOTTOM
            ),
            border=8,
        )

        # ---------------------------------------------------------------------
        # DPI
        # ---------------------------------------------------------------------

        resolution_box.Add(
            wx.StaticText(
                panel,
                label=(
                    "Роздільна здатність "
                    "/ крок растра:"
                ),
            ),
            flag=wx.LEFT | wx.TOP,
            border=8,
        )

        dpi_choices = [
            (
                f"{dpi} DPI / "
                f"крок {format_mm(step)} мм"
            )
            for dpi, step in DPI_PRESETS
        ]

        self.dpi_chooser = wx.ComboBox(
            panel,
            choices=dpi_choices,
            style=wx.CB_READONLY,
        )

        # DEFAULT = 508 DPI
        default_dpi_index = 0

        for index, (dpi, _) in enumerate(
            DPI_PRESETS
        ):

            if dpi == 508:
                default_dpi_index = index
                break

        self.dpi_chooser.SetSelection(
            default_dpi_index
        )

        self.dpi_chooser.Bind(
            wx.EVT_COMBOBOX,
            self.OnDpiChanged,
        )

        resolution_box.Add(
            self.dpi_chooser,
            flag=(
                wx.EXPAND
                | wx.LEFT
                | wx.RIGHT
            ),
            border=8,
        )

        self.dpi_info_label = (
            wx.StaticText(
                panel,
                label="",
            )
        )

        resolution_box.Add(
            self.dpi_info_label,
            flag=(
                wx.EXPAND
                | wx.LEFT
                | wx.RIGHT
                | wx.TOP
            ),
            border=8,
        )

        # ---------------------------------------------------------------------
        # Format
        # ---------------------------------------------------------------------

        format_row = wx.BoxSizer(
            wx.HORIZONTAL
        )

        format_row.Add(
            wx.StaticText(
                panel,
                label="Формат:",
            ),
            flag=(
                wx.ALIGN_CENTER_VERTICAL
                | wx.RIGHT
            ),
            border=8,
        )

        self.format_chooser = (
            wx.ComboBox(
                panel,
                choices=[
                    "PNG",
                    "TIFF",
                ],
                style=wx.CB_READONLY,
            )
        )

        self.format_chooser.SetSelection(
            0
        )

        format_row.Add(
            self.format_chooser,
            proportion=1,
        )

        resolution_box.Add(
            format_row,
            flag=(
                wx.EXPAND
                | wx.ALL
            ),
            border=8,
        )

        main.Add(
            resolution_box,
            flag=(
                wx.EXPAND
                | wx.ALL
            ),
            border=10,
        )

        # =====================================================================
        # PHOTOMASK
        # =====================================================================

        mask_box = wx.StaticBoxSizer(
            wx.VERTICAL,
            panel,
            "Фотошаблон",
        )

        # ---------------------------------------------------------------------
        # Polarity
        # ---------------------------------------------------------------------

        mask_box.Add(
            wx.StaticText(
                panel,
                label="Полярність:",
            ),
            flag=wx.LEFT | wx.TOP,
            border=8,
        )

        self.polarity_chooser = (
            wx.ComboBox(
                panel,
                choices=[
                    "Чорне на білому",
                    "Біле на чорному",
                ],
                style=wx.CB_READONLY,
            )
        )

        self.polarity_chooser.SetSelection(
            0
        )

        mask_box.Add(
            self.polarity_chooser,
            flag=(
                wx.EXPAND
                | wx.LEFT
                | wx.RIGHT
            ),
            border=8,
        )

        # ---------------------------------------------------------------------
        # Extra invert
        # ---------------------------------------------------------------------

        self.invert_check = (
            wx.CheckBox(
                panel,
                label=(
                    "Додатково інвертувати "
                    "результат"
                ),
            )
        )

        mask_box.Add(
            self.invert_check,
            flag=(
                wx.LEFT
                | wx.RIGHT
                | wx.TOP
            ),
            border=8,
        )

        # ---------------------------------------------------------------------
        # Mirror
        # ---------------------------------------------------------------------

        mirror_row = wx.BoxSizer(
            wx.HORIZONTAL
        )

        self.mirror_x_check = (
            wx.CheckBox(
                panel,
                label=(
                    "Mirror X "
                    "(ліво ↔ право)"
                ),
            )
        )

        self.mirror_y_check = (
            wx.CheckBox(
                panel,
                label=(
                    "Mirror Y "
                    "(верх ↔ низ)"
                ),
            )
        )

        mirror_row.Add(
            self.mirror_x_check,
            proportion=1,
        )

        mirror_row.Add(
            self.mirror_y_check,
            proportion=1,
        )

        mask_box.Add(
            mirror_row,
            flag=(
                wx.EXPAND
                | wx.LEFT
                | wx.RIGHT
                | wx.TOP
            ),
            border=8,
        )

        # ---------------------------------------------------------------------
        # Drill
        # ---------------------------------------------------------------------

        mask_box.Add(
            wx.StaticText(
                panel,
                label=(
                    "Отвори в контактних "
                    "площадках:"
                ),
            ),
            flag=(
                wx.LEFT
                | wx.RIGHT
                | wx.TOP
            ),
            border=8,
        )

        drill_choices = [
            label
            for label, value
            in self.drill_shape_options
        ]

        self.drill_chooser = (
            wx.ComboBox(
                panel,
                choices=drill_choices,
                style=wx.CB_READONLY,
            )
        )

        # DEFAULT = actual size
        self.drill_chooser.SetSelection(
            2
        )

        mask_box.Add(
            self.drill_chooser,
            flag=(
                wx.EXPAND
                | wx.LEFT
                | wx.RIGHT
            ),
            border=8,
        )

        # ---------------------------------------------------------------------
        # Binary
        # ---------------------------------------------------------------------

        self.binary_check = (
            wx.CheckBox(
                panel,
                label=(
                    "Жорстке ч/б без сірих "
                    "пікселів "
                    "(рекомендовано "
                    "для лазера)"
                ),
            )
        )

        self.binary_check.SetValue(
            True
        )

        mask_box.Add(
            self.binary_check,
            flag=(
                wx.LEFT
                | wx.RIGHT
                | wx.TOP
            ),
            border=8,
        )

        # ---------------------------------------------------------------------
        # Threshold
        # ---------------------------------------------------------------------

        threshold_row = wx.BoxSizer(
            wx.HORIZONTAL
        )

        threshold_row.Add(
            wx.StaticText(
                panel,
                label="Поріг ч/б:",
            ),
            flag=(
                wx.ALIGN_CENTER_VERTICAL
                | wx.RIGHT
            ),
            border=6,
        )

        self.threshold_input = (
            wx.TextCtrl(
                panel,
                value="128",
                size=(70, -1),
            )
        )

        threshold_row.Add(
            self.threshold_input
        )

        threshold_row.Add(
            wx.StaticText(
                panel,
                label="   (0…255)",
            ),
            flag=wx.ALIGN_CENTER_VERTICAL,
        )

        mask_box.Add(
            threshold_row,
            flag=(
                wx.LEFT
                | wx.RIGHT
                | wx.TOP
                | wx.BOTTOM
            ),
            border=8,
        )

        main.Add(
            mask_box,
            flag=(
                wx.EXPAND
                | wx.LEFT
                | wx.RIGHT
                | wx.BOTTOM
            ),
            border=10,
        )

        # =====================================================================
        # OUTPUT AREA / MARGIN
        # =====================================================================

        area_box = wx.StaticBoxSizer(
            wx.VERTICAL,
            panel,
            "Область експорту / відступ",
        )

        self.area_chooser = (
            wx.ComboBox(
                panel,
                choices=[
                    "Весь лист",
                    "Поточний розмір сторінки",
                    "По контуру плати (Edge.Cuts)",
                    "По фактичному вмісту шарів",
                ],
                style=wx.CB_READONLY,
            )
        )

        # Для фотошаблону найпередбачуваніший default.
        self.area_chooser.SetSelection(
            2
        )

        self.area_chooser.Bind(
            wx.EVT_COMBOBOX,
            self.OnAreaChanged,
        )

        area_box.Add(
            self.area_chooser,
            flag=(
                wx.EXPAND
                | wx.ALL
            ),
            border=8,
        )

        # ---------------------------------------------------------------------
        # Drawing sheet
        # ---------------------------------------------------------------------

        self.drawing_sheet_check = (
            wx.CheckBox(
                panel,
                label=(
                    "Відображати drawing sheet "
                    "(рамка та title block)"
                ),
            )
        )

        self.drawing_sheet_check.SetValue(
            True
        )

        area_box.Add(
            self.drawing_sheet_check,
            flag=(
                wx.LEFT
                | wx.RIGHT
                | wx.BOTTOM
            ),
            border=8,
        )

        self.drawing_sheet_check.Bind(
            wx.EVT_CHECKBOX,
            self.OnDrawingSheetChanged,
        )

        # ---------------------------------------------------------------------
        # Margin
        # ---------------------------------------------------------------------

        margin_row = wx.BoxSizer(
            wx.HORIZONTAL
        )

        margin_row.Add(
            wx.StaticText(
                panel,
                label="Відступ:",
            ),
            flag=(
                wx.ALIGN_CENTER_VERTICAL
                | wx.RIGHT
            ),
            border=6,
        )

        self.margin_input = (
            wx.TextCtrl(
                panel,
                value="0.0",
                size=(75, -1),
            )
        )

        margin_row.Add(
            self.margin_input
        )

        margin_row.Add(
            wx.StaticText(
                panel,
                label=" мм (з кожного боку)",
            ),
            flag=wx.ALIGN_CENTER_VERTICAL,
        )

        area_box.Add(
            margin_row,
            flag=(
                wx.LEFT
                | wx.RIGHT
                | wx.BOTTOM
            ),
            border=8,
        )

        warning = wx.StaticText(
            panel,
            label=(
                "Відступ доступний для Edge.Cuts та crop по вмісту. "
                "Crop по фактичному вмісту змінює початок координат; "
                "для суміщення кількох шарів використовуйте Edge.Cuts."
            ),
        )

        warning.Wrap(600)

        area_box.Add(
            warning,
            flag=(
                wx.LEFT
                | wx.RIGHT
                | wx.BOTTOM
            ),
            border=8,
        )

        main.Add(
            area_box,
            flag=(
                wx.EXPAND
                | wx.LEFT
                | wx.RIGHT
                | wx.BOTTOM
            ),
            border=10,
        )

        # =====================================================================
        # CLI
        # =====================================================================

        cli_box = wx.StaticBoxSizer(
            wx.VERTICAL,
            panel,
            "KiCad CLI",
        )

        cli_label = (
            "Шлях до kicad-cli.exe:"
            if sys.platform.startswith(
                "win"
            )
            else "Шлях до kicad-cli:"
        )

        cli_box.Add(
            wx.StaticText(
                panel,
                label=cli_label,
            ),
            flag=wx.LEFT | wx.TOP,
            border=8,
        )

        cli_row = wx.BoxSizer(
            wx.HORIZONTAL
        )

        self.cli_path_input = (
            wx.TextCtrl(
                panel,
                value=self.find_kicad_cli(),
            )
        )

        cli_row.Add(
            self.cli_path_input,
            proportion=1,
            flag=wx.EXPAND,
        )

        browse_button = wx.Button(
            panel,
            label="Огляд...",
        )

        browse_button.Bind(
            wx.EVT_BUTTON,
            self.OnBrowseCLI,
        )

        cli_row.Add(
            browse_button,
            flag=wx.LEFT,
            border=5,
        )

        cli_box.Add(
            cli_row,
            flag=(
                wx.EXPAND
                | wx.LEFT
                | wx.RIGHT
                | wx.BOTTOM
            ),
            border=8,
        )

        main.Add(
            cli_box,
            flag=(
                wx.EXPAND
                | wx.LEFT
                | wx.RIGHT
                | wx.BOTTOM
            ),
            border=10,
        )

        # =====================================================================
        # EXPORT
        # =====================================================================

        export_button = wx.Button(
            panel,
            label=(
                "Експортувати "
                "фотошаблон"
            ),
        )

        export_button.Bind(
            wx.EVT_BUTTON,
            self.OnExport,
        )

        main.Add(
            export_button,
            flag=(
                wx.ALIGN_CENTER
                | wx.BOTTOM
            ),
            border=12,
        )

        panel.SetSizer(main)

        # ---------------------------------------------------------------------
        # Let wx calculate the dialog size.
        #
        # Це навмисно без size=(620,730), оскільки Linux/Windows мають
        # різні метрики шрифтів та кнопок.
        # ---------------------------------------------------------------------

        main.Fit(panel)

        self.Fit()

        self.Layout()

        self.OnDpiChanged(
            None
        )

        self.OnAreaChanged(
            None
        )

    # =========================================================================
    # DPI
    # =========================================================================

    def get_selected_dpi(self):

        index = (
            self.dpi_chooser.GetSelection()
        )

        if (
            index == wx.NOT_FOUND
            or index >= len(DPI_PRESETS)
        ):
            raise RuntimeError(
                "Не вибрано DPI."
            )

        return DPI_PRESETS[index]

    def OnDpiChanged(
        self,
        event,
    ):
        try:

            dpi, step_mm = (
                self.get_selected_dpi()
            )

            px_010 = (
                0.10 / step_mm
            )

            px_015 = (
                0.15 / step_mm
            )

            px_020 = (
                0.20 / step_mm
            )

            self.dpi_info_label.SetLabel(
                f"1 px = "
                f"{format_mm(step_mm)} мм    |    "
                f"0.10 мм = "
                f"{px_010:.2f} px    |    "
                f"0.15 мм = "
                f"{px_015:.2f} px    |    "
                f"0.20 мм = "
                f"{px_020:.2f} px"
            )

        except Exception:

            self.dpi_info_label.SetLabel(
                ""
            )

    # =========================================================================
    # Output area
    # =========================================================================

    def get_area_mode(self):

        index = (
            self.area_chooser.GetSelection()
        )

        if index == wx.NOT_FOUND:
            return 2

        return index

    def OnAreaChanged(
        self,
        event,
    ):
        mode = self.get_area_mode()

        # 0 = entire sheet
        # 1 = current page size
        # 2 = Edge.Cuts
        # 3 = actual content

        # Margin applies to Edge.Cuts and content modes.
        self.margin_input.Enable(
            mode in (2, 3)
        )

        # Drawing sheet is meaningful only for sheet/page modes.
        drawing_sheet_allowed = (
            mode in (0, 1)
        )

        if drawing_sheet_allowed:
            self.drawing_sheet_check.Enable(
                True
            )
            self.drawing_sheet_check.SetValue(
                self._drawing_sheet_preference
            )
        else:
            if self.drawing_sheet_check.IsEnabled():
                self._drawing_sheet_preference = (
                    self.drawing_sheet_check.GetValue()
                )

            self.drawing_sheet_check.SetValue(
                False
            )
            self.drawing_sheet_check.Enable(
                False
            )

        self.Layout()

    def OnDrawingSheetChanged(
        self,
        event,
    ):
        self._drawing_sheet_preference = (
            self.drawing_sheet_check.GetValue()
        )
        self.Layout()

    # =========================================================================
    # Layer selection
    # =========================================================================

    def get_selected_layers(self):

        selected_layers = []

        for index, layer_name in enumerate(
            self.layer_names
        ):

            if self.layer_chooser.IsChecked(
                index
            ):
                selected_layers.append(
                    layer_name
                )

        if not selected_layers:
            raise RuntimeError(
                "Будь ласка, виберіть "
                "хоча б один шар."
            )

        return selected_layers

    # =========================================================================
    # CLI search
    # =========================================================================

    def find_kicad_cli(self):

        executable_name = (
            "kicad-cli.exe"
            if sys.platform.startswith(
                "win"
            )
            else "kicad-cli"
        )

        # ---------------------------------------------------------------------
        # PATH
        # ---------------------------------------------------------------------

        found = shutil.which(
            executable_name
        )

        if found:
            return os.path.abspath(
                found
            )

        # ---------------------------------------------------------------------
        # Windows
        # ---------------------------------------------------------------------

        if sys.platform.startswith(
            "win"
        ):

            if sys.executable:

                candidate = os.path.join(
                    os.path.dirname(
                        sys.executable
                    ),
                    "kicad-cli.exe",
                )

                if os.path.isfile(
                    candidate
                ):
                    return candidate

            for drive in (
                "C",
                "D",
                "E",
                "F",
            ):

                for version in (
                    "10.0",
                    "10.1",
                    "9.0",
                    "8.0",
                ):

                    candidate = (
                        f"{drive}:\\Program Files\\"
                        f"KiCad\\{version}\\"
                        f"bin\\kicad-cli.exe"
                    )

                    if os.path.isfile(
                        candidate
                    ):
                        return candidate

        # ---------------------------------------------------------------------
        # Linux
        # ---------------------------------------------------------------------

        else:

            linux_candidates = [
                "/usr/bin/kicad-cli",
                "/usr/local/bin/kicad-cli",
                os.path.expanduser(
                    "~/.local/bin/kicad-cli"
                ),
            ]

            # Try paths relative to pcbnew
            try:

                pcbnew_dir = os.path.dirname(
                    os.path.abspath(
                        pcbnew.__file__
                    )
                )

                linux_candidates.extend([
                    os.path.join(
                        pcbnew_dir,
                        "kicad-cli",
                    ),
                    os.path.join(
                        os.path.dirname(
                            pcbnew_dir
                        ),
                        "bin",
                        "kicad-cli",
                    ),
                    os.path.join(
                        os.path.dirname(
                            os.path.dirname(
                                pcbnew_dir
                            )
                        ),
                        "bin",
                        "kicad-cli",
                    ),
                ])

            except Exception:
                pass

            # Try relative to Python
            if sys.executable:

                python_dir = os.path.dirname(
                    os.path.abspath(
                        sys.executable
                    )
                )

                linux_candidates.extend([
                    os.path.join(
                        python_dir,
                        "kicad-cli",
                    ),
                    os.path.join(
                        python_dir,
                        "bin",
                        "kicad-cli",
                    ),
                    os.path.join(
                        os.path.dirname(
                            python_dir
                        ),
                        "bin",
                        "kicad-cli",
                    ),
                ])

            seen = set()

            for candidate in (
                linux_candidates
            ):

                candidate = os.path.normpath(
                    candidate
                )

                if candidate in seen:
                    continue

                seen.add(candidate)

                if (
                    os.path.isfile(
                        candidate
                    )
                    and os.access(
                        candidate,
                        os.X_OK,
                    )
                ):
                    return candidate

        return executable_name

    def OnBrowseCLI(
        self,
        event,
    ):

        if sys.platform.startswith(
            "win"
        ):

            wildcard = (
                "kicad-cli.exe|"
                "kicad-cli.exe|"
                "Усі файли|*.*"
            )

        else:

            wildcard = (
                "kicad-cli|"
                "kicad-cli|"
                "Усі файли|*"
            )

        with wx.FileDialog(
            self,
            "Виберіть kicad-cli",
            wildcard=wildcard,
            style=(
                wx.FD_OPEN
                | wx.FD_FILE_MUST_EXIST
            ),
        ) as dialog:

            if (
                dialog.ShowModal()
                == wx.ID_CANCEL
            ):
                return

            self.cli_path_input.SetValue(
                dialog.GetPath()
            )

    # =========================================================================
    # EXPORT WRAPPER
    # =========================================================================

    def OnExport(
        self,
        event,
    ):

        try:

            self.OnExportImpl()

        except Exception:

            wx.MessageBox(
                "Помилка експорту:\n\n"
                + traceback.format_exc(),
                "Помилка",
                wx.OK
                | wx.ICON_ERROR,
            )

    # =========================================================================
    # EXPORT
    # =========================================================================

    def OnExportImpl(self):

        # ---------------------------------------------------------------------
        # Layers
        # ---------------------------------------------------------------------

        layer_names = (
            self.get_selected_layers()
        )

        layer_list = ",".join(
            layer_names
        )

        # ---------------------------------------------------------------------
        # DPI
        # ---------------------------------------------------------------------

        dpi, step_mm = (
            self.get_selected_dpi()
        )

        # ---------------------------------------------------------------------
        # Format
        # ---------------------------------------------------------------------

        fmt = (
            self.format_chooser
            .GetValue()
            .lower()
        )

        # ---------------------------------------------------------------------
        # Binary
        # ---------------------------------------------------------------------

        make_binary = (
            self.binary_check
            .GetValue()
        )

        try:

            threshold = int(
                self.threshold_input
                .GetValue()
            )

        except ValueError:

            raise RuntimeError(
                "Поріг ч/б повинен бути "
                "цілим числом 0…255."
            )

        if not (
            0 <= threshold <= 255
        ):

            raise RuntimeError(
                "Поріг ч/б повинен бути "
                "в межах 0…255."
            )

        # ---------------------------------------------------------------------
        # Margin
        # ---------------------------------------------------------------------

        try:

            margin_mm = float(
                self.margin_input
                .GetValue()
                .replace(",", ".")
            )

        except ValueError:

            raise RuntimeError(
                "Некоректне значення відступу."
            )

        if margin_mm < 0:

            raise RuntimeError(
                "Відступ не може "
                "бути від'ємним."
            )

        # ---------------------------------------------------------------------
        # Drill
        # ---------------------------------------------------------------------

        drill_index = (
            self.drill_chooser
            .GetSelection()
        )

        if (
            drill_index == wx.NOT_FOUND
            or drill_index
            >= len(
                self.drill_shape_options
            )
        ):

            raise RuntimeError(
                "Не вибрано режим "
                "відмальовування отворів."
            )

        drill_shape_opt = (
            self.drill_shape_options[
                drill_index
            ][1]
        )

        # ---------------------------------------------------------------------
        # CLI
        # ---------------------------------------------------------------------

        cli_path = (
            self.cli_path_input
            .GetValue()
            .strip()
        )

        if not cli_path:

            raise RuntimeError(
                "Не задано шлях "
                "до kicad-cli."
            )

        if os.path.isabs(
            cli_path
        ):

            if not os.path.isfile(
                cli_path
            ):

                raise RuntimeError(
                    "kicad-cli не знайдено:\n"
                    f"{cli_path}"
                )

            if (
                not sys.platform.startswith(
                    "win"
                )
                and not os.access(
                    cli_path,
                    os.X_OK,
                )
            ):

                raise RuntimeError(
                    "kicad-cli не має "
                    "права на виконання:\n"
                    f"{cli_path}"
                )

        else:

            resolved = shutil.which(
                cli_path
            )

            if not resolved:

                raise RuntimeError(
                    f"Не вдалося знайти "
                    f"'{cli_path}' через PATH."
                )

            cli_path = resolved

        # ---------------------------------------------------------------------
        # wx SVG
        # ---------------------------------------------------------------------

        if not hasattr(
            wx,
            "BitmapBundle",
        ):

            raise RuntimeError(
                "Ця збірка wxWidgets "
                "не має wx.BitmapBundle."
            )

        if not hasattr(
            wx.BitmapBundle,
            "FromSVGFile",
        ):

            raise RuntimeError(
                "Ця збірка wxWidgets "
                "не підтримує "
                "wx.BitmapBundle."
                "FromSVGFile()."
            )

        # ---------------------------------------------------------------------
        # Board paths
        # ---------------------------------------------------------------------

        board_dir = os.path.dirname(
            self.board_path
        )

        board_base = os.path.splitext(
            os.path.basename(
                self.board_path
            )
        )[0]

        layer_file_part = "_".join(
            layer_name
            .replace(".", "_")
            .replace("/", "_")
            .replace("\\", "_")
            .replace(" ", "_")
            for layer_name in layer_names
        )

        svg_file_name = (
            f"{board_base}_"
            f"{layer_file_part}.svg"
        )

        svg_file_path = os.path.join(
            board_dir,
            svg_file_name,
        )

        raster_file_name = (
            f"{board_base}_"
            f"{layer_file_part}."
            f"{fmt}"
        )

        raster_file_path = os.path.join(
            board_dir,
            raster_file_name,
        )

        # ---------------------------------------------------------------------
        # Polarity
        # ---------------------------------------------------------------------

        white_on_black = (
            self.polarity_chooser
            .GetSelection()
            == 1
        )

        extra_invert = (
            self.invert_check
            .GetValue()
        )

        invert_output = (
            bool(white_on_black)
            ^ bool(extra_invert)
        )

        # ---------------------------------------------------------------------
        # Mirror
        # ---------------------------------------------------------------------

        mirror_x = (
            self.mirror_x_check
            .GetValue()
        )

        mirror_y = (
            self.mirror_y_check
            .GetValue()
        )

        # ---------------------------------------------------------------------
        # Output area
        #
        # 0 = entire sheet
        # 1 = current page size
        # 2 = Edge.Cuts
        # 3 = actual content
        # ---------------------------------------------------------------------

        area_mode = (
            self.get_area_mode()
        )

        # ---------------------------------------------------------------------
        # Drawing sheet
        # ---------------------------------------------------------------------

        drawing_sheet = (
            self.drawing_sheet_check
            .GetValue()
        )

        if area_mode in (
            2,
            3,
        ):
            drawing_sheet = False

        # =====================================================================
        # 1. PCB -> SVG
        # =====================================================================

        if os.path.exists(
            svg_file_path
        ):

            try:

                os.remove(
                    svg_file_path
                )

            except Exception:
                pass

        args = [
            cli_path,

            "pcb",
            "export",
            "svg",

            "--mode-single",

            "--scale",
            "1",

            "--black-and-white",

            "--drill-shape-opt",
            str(drill_shape_opt),
        ]

        # ---------------------------------------------------------------------
        # Page size / output area
        # ---------------------------------------------------------------------
        #
        # KiCad:
        #   --page-size-mode 0 = entire sheet
        #   --page-size-mode 1 = current page size
        #   --fit-page-to-board = board / Edge.Cuts size
        #
        # Content mode is first exported at board size and then cropped
        # by Python after rasterization.
        # ---------------------------------------------------------------------

        if area_mode == 0:
            args.extend([
                "--page-size-mode",
                "0",
            ])

        elif area_mode == 1:
            args.extend([
                "--page-size-mode",
                "1",
            ])

        elif area_mode in (
            2,
            3,
        ):
            args.append(
                "--fit-page-to-board"
            )

        else:
            raise RuntimeError(
                f"Невідомий режим області: {area_mode}"
            )

        # ---------------------------------------------------------------------
        # Drawing sheet
        # ---------------------------------------------------------------------

        if not drawing_sheet:
            args.append(
                "--exclude-drawing-sheet"
            )

        # ---------------------------------------------------------------------
        # Layers / output / input
        # ---------------------------------------------------------------------
        # Positional INPUT_FILE intentionally stays last.

        args.extend([
            "-l",
            layer_list,

            "-o",
            svg_file_path,
        ])

        args.append(
            self.board_path
        )

        # ---------------------------------------------------------------------
        # Execute
        # ---------------------------------------------------------------------

        creationflags = 0

        if sys.platform.startswith(
            "win"
        ):

            creationflags = getattr(
                subprocess,
                "CREATE_NO_WINDOW",
                0,
            )

        try:

            result = subprocess.run(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                creationflags=creationflags,
                timeout=30,
            )

        except subprocess.TimeoutExpired:

            raise RuntimeError(
                "kicad-cli не завершив "
                "експорт за 30 секунд."
            )

        # ---------------------------------------------------------------------
        # CLI result
        # ---------------------------------------------------------------------

        if result.returncode != 0:

            raise RuntimeError(
                "KiCad не зміг створити SVG.\n\n"
                f"{result.stderr}\n"
                f"{result.stdout}"
            )

        if not os.path.isfile(
            svg_file_path
        ):

            raise RuntimeError(
                "KiCad не створив "
                "SVG-файл."
            )


        # ---------------------------------------------------------------------
        # Edge.Cuts margin
        # ---------------------------------------------------------------------
        # For Edge.Cuts mode the SVG itself is expanded, so the saved
        # SVG and the final raster have identical physical dimensions.

        if (
            area_mode == 2
            and margin_mm > 0
        ):
            expand_svg_canvas(
                svg_file_path,
                margin_mm,
            )

        # =====================================================================
        # 2. SVG physical size
        # =====================================================================

        width_in, height_in = (
            get_svg_size_inches(
                svg_file_path
            )
        )

        pixel_width = max(
            1,
            int(
                round(
                    width_in * dpi
                )
            ),
        )

        pixel_height = max(
            1,
            int(
                round(
                    height_in * dpi
                )
            ),
        )

        total_pixels = (
            pixel_width
            * pixel_height
        )

        if (
            pixel_width > 100000
            or pixel_height > 100000
        ):

            raise RuntimeError(
                "Растр виходить "
                "занадто великим:\n"
                f"{pixel_width} × "
                f"{pixel_height} px"
            )

        if total_pixels > 300_000_000:

            raise RuntimeError(
                "Растр виходить "
                "занадто великим:\n\n"
                f"{pixel_width} × "
                f"{pixel_height} px\n"
                f"{total_pixels / 1_000_000:.1f} Мп\n\n"
                "Виберіть менший DPI."
            )

        # =====================================================================
        # 3. SVG -> Bitmap
        # =====================================================================

        target_size = wx.Size(
            pixel_width,
            pixel_height,
        )

        bundle = (
            wx.BitmapBundle
            .FromSVGFile(
                svg_file_path,
                target_size,
            )
        )

        if not bundle.IsOk():

            raise RuntimeError(
                "wxWidgets не зміг "
                "завантажити SVG."
            )

        bitmap = bundle.GetBitmap(
            target_size
        )

        if not bitmap.IsOk():

            raise RuntimeError(
                "wxWidgets не зміг "
                "растеризувати SVG."
            )

        image = (
            bitmap.ConvertToImage()
        )

        if not image.IsOk():

            raise RuntimeError(
                "Не вдалося створити "
                "wx.Image."
            )

        # =====================================================================
        # 4. Processing
        # =====================================================================

        image, bbox = process_image(
            image=image,
            make_binary=make_binary,
            threshold=threshold,
            invert_output=invert_output,
        )

        # =====================================================================
        # 5. Crop by actual content
        # =====================================================================

        if area_mode == 3:

            margin_px = int(
                round(
                    margin_mm
                    / step_mm
                )
            )

            background_value = (
                0
                if invert_output
                else 255
            )

            image = crop_to_content(
                image,
                bbox,
                margin_px,
                background_value,
            )

        # =====================================================================
        # 6. Mirror
        # =====================================================================

        if mirror_x:

            image = image.Mirror(
                True
            )

        if mirror_y:

            image = image.Mirror(
                False
            )

        # =====================================================================
        # 7. Save raster
        # =====================================================================

        if os.path.exists(
            raster_file_path
        ):

            try:

                os.remove(
                    raster_file_path
                )

            except Exception:
                pass

        # ---------------------------------------------------------------------
        # PNG
        # ---------------------------------------------------------------------

        if fmt == "png":

            if not image.SaveFile(
                raster_file_path,
                wx.BITMAP_TYPE_PNG,
            ):

                raise RuntimeError(
                    "Не вдалося "
                    "зберегти PNG."
                )

            set_png_dpi(
                raster_file_path,
                dpi,
            )

        # ---------------------------------------------------------------------
        # TIFF
        # ---------------------------------------------------------------------

        elif fmt == "tiff":

            if hasattr(
                wx,
                "IMAGE_OPTION_RESOLUTIONUNIT",
            ):

                image.SetOption(
                    wx.IMAGE_OPTION_RESOLUTIONUNIT,
                    wx.IMAGE_RESOLUTION_INCHES,
                )

            if hasattr(
                wx,
                "IMAGE_OPTION_RESOLUTION",
            ):

                image.SetOption(
                    wx.IMAGE_OPTION_RESOLUTION,
                    dpi,
                )

            if hasattr(
                wx,
                "IMAGE_OPTION_RESOLUTIONX",
            ):

                image.SetOption(
                    wx.IMAGE_OPTION_RESOLUTIONX,
                    dpi,
                )

            if hasattr(
                wx,
                "IMAGE_OPTION_RESOLUTIONY",
            ):

                image.SetOption(
                    wx.IMAGE_OPTION_RESOLUTIONY,
                    dpi,
                )

            if not image.SaveFile(
                raster_file_path,
                wx.BITMAP_TYPE_TIFF,
            ):

                raise RuntimeError(
                    "Не вдалося "
                    "зберегти TIFF."
                )

        else:

            raise RuntimeError(
                f"Непідтримуваний "
                f"формат: {fmt}"
            )

        # =====================================================================
        # 8. Final information
        # =====================================================================

        final_width_px = (
            image.GetWidth()
        )

        final_height_px = (
            image.GetHeight()
        )

        final_width_mm = (
            final_width_px
            * step_mm
        )

        final_height_mm = (
            final_height_px
            * step_mm
        )

        polarity_text = (
            "біле на чорному"
            if invert_output
            else "чорне на білому"
        )

        drill_text = (
            self.drill_shape_options[
                drill_index
            ][0]
        )

        mirror_parts = []

        if mirror_x:
            mirror_parts.append(
                "X"
            )

        if mirror_y:
            mirror_parts.append(
                "Y"
            )

        mirror_text = (
            ", ".join(
                mirror_parts
            )
            if mirror_parts
            else "немає"
        )

        area_texts = [
            "весь лист",
            "поточний розмір сторінки",
            "по контуру плати (Edge.Cuts)",
            "по фактичному вмісту шарів",
        ]

        area_text = area_texts[
            area_mode
        ]

        drawing_text = (
            "так"
            if drawing_sheet
            else "ні"
        )

        wx.MessageBox(

            "Фотошаблон успішно "
            "експортовано!\n\n"

            f"Шари:\n"
            f"{', '.join(layer_names)}\n\n"

            f"DPI: {dpi}\n"

            f"Крок растра: "
            f"{format_mm(step_mm)} мм/px\n\n"

            f"Розмір: "
            f"{final_width_px} × "
            f"{final_height_px} px\n"

            f"Фізичний розмір: "
            f"{final_width_mm:.3f} × "
            f"{final_height_mm:.3f} мм\n\n"

            f"Полярність: "
            f"{polarity_text}\n"

            f"Отвори: "
            f"{drill_text}\n"

            f"Mirror: "
            f"{mirror_text}\n"

            f"Область експорту: "
            f"{area_text}\n"

            f"Відступ: "
            f"{format_mm(margin_mm)} мм\n"

            f"Drawing sheet: "
            f"{drawing_text}\n"

            f"Жорстке ч/б: "
            f"{'так' if make_binary else 'ні'}\n\n"

            f"SVG:\n"
            f"{svg_file_path}\n\n"

            f"Растр:\n"
            f"{raster_file_path}",

            "Готово",

            wx.OK
            | wx.ICON_INFORMATION,
        )

        self.Close()


# =============================================================================
# ACTION PLUGIN
# =============================================================================

class ExportRasterPlugin(
    pcbnew.ActionPlugin
):

    def defaults(self):

        self.name = (
            "Експорт шару "
            "для лазерної засвітки"
        )

        self.category = (
            "Manufacturing"
        )

        self.description = (
            "Експортує шари PCB "
            "у SVG + PNG/TIFF "
            "із заданим DPI, "
            "полярністю, "
            "отворами, mirror "
            "та налаштуванням листа."
        )

        self.show_toolbar_button = True

    def Run(self):

        board = (
            pcbnew.GetBoard()
        )

        board_path = (
            board.GetFileName()
        )

        if not board_path:

            wx.MessageBox(
                "Будь ласка, збережіть "
                "плату перед експортом.",

                "Помилка",

                wx.OK
                | wx.ICON_ERROR,
            )

            return

        dialog = ExportRasterDialog(
            None,
            board_path,
        )

        dialog.ShowModal()

        dialog.Destroy()


ExportRasterPlugin().register()