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

# DPI presets з “красивим” метричним кроком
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

        width = svg_length_to_inches(root.attrib.get("width"))
        height = svg_length_to_inches(root.attrib.get("height"))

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


def set_png_dpi(filename, dpi):
    with open(filename, "rb") as file:
        data = file.read()

    signature = b"\x89PNG\r\n\x1a\n"

    if not data.startswith(signature):
        raise RuntimeError("Файл не є коректним PNG.")

    pixels_per_meter = int(round(float(dpi) / 0.0254))

    phys_data = struct.pack(
        ">IIB",
        pixels_per_meter,
        pixels_per_meter,
        1,
    )

    chunk_type = b"pHYs"
    crc = zlib.crc32(chunk_type + phys_data) & 0xFFFFFFFF

    phys_chunk = (
        struct.pack(">I", len(phys_data))
        + chunk_type
        + phys_data
        + struct.pack(">I", crc)
    )

    result = bytearray(signature)

    pos = len(signature)
    inserted = False

    while pos < len(data):
        if pos + 12 > len(data):
            raise RuntimeError("Пошкоджена структура PNG.")

        length = struct.unpack(">I", data[pos:pos + 4])[0]
        chunk_name = data[pos + 4:pos + 8]
        chunk_end = pos + 12 + length

        if chunk_end > len(data):
            raise RuntimeError("Пошкоджена структура PNG.")

        # не копіюємо старий pHYs
        if chunk_name != b"pHYs":
            result.extend(data[pos:chunk_end])

        # вставляємо новий pHYs після IHDR
        if chunk_name == b"IHDR" and not inserted:
            result.extend(phys_chunk)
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
    result = bytearray(len(gray_data) * 3)
    result[0::3] = gray_data
    result[1::3] = gray_data
    result[2::3] = gray_data
    return result


def find_black_bbox(mask_data, width, height):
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
        row = mask_data[start:end]

        first = row.find(b"\x00")
        if first == -1:
            continue

        last = row.rfind(b"\x00")

        if first < min_x:
            min_x = first
        if last > max_x:
            max_x = last
        if y < min_y:
            min_y = y

        max_y = y

    if max_x < min_x:
        return None

    return (min_x, min_y, max_x, max_y)


def process_image(image, make_binary, threshold, invert_output):
    """
    Коректна обробка SVG від KiCad:
    1. RGB -> grayscale
    2. Якщо є alpha — композитимо на білий фон
    3. Шукаємо bbox
    4. Опційно binary threshold
    5. Опційно invert
    """

    width = image.GetWidth()
    height = image.GetHeight()

    gray_image = image.ConvertToGreyscale()

    if not gray_image.IsOk():
        raise RuntimeError(
            "Не вдалося перетворити зображення у grayscale."
        )

    # після ConvertToGreyscale R == G == B
    gray_rgb = bytes(gray_image.GetDataBuffer())[0::3]

    # Композитимо alpha на білий фон:
    # result = gray * a + 255 * (1-a)
    if image.HasAlpha():
        alpha = bytes(image.GetAlphaBuffer())

        gray = bytes(
            (
                g * a
                + 255 * (255 - a)
                + 127
            ) // 255
            for g, a in zip(gray_rgb, alpha)
        )
    else:
        gray = gray_rgb

    # bbox для crop
    crop_table = bytes(
        0 if value < CONTENT_CUTOFF else 255
        for value in range(256)
    )
    crop_mask = gray.translate(crop_table)

    bbox = find_black_bbox(
        crop_mask,
        width,
        height,
    )

    # binary threshold
    if make_binary:
        threshold_table = bytes(
            0 if value < threshold else 255
            for value in range(256)
        )
        gray = gray.translate(threshold_table)

    # invert
    if invert_output:
        invert_table = bytes(
            255 - value
            for value in range(256)
        )
        gray = gray.translate(invert_table)

    rgb_output = gray_to_rgb(gray)
    replace_image_rgb(image, rgb_output)

    if image.HasAlpha():
        image.ClearAlpha()

    return image, bbox


def crop_to_content(image, bbox, margin_px):
    if bbox is None:
        raise RuntimeError(
            "На вибраному шарі не знайдено графіки."
        )

    min_x, min_y, max_x, max_y = bbox

    min_x = max(0, min_x - margin_px)
    min_y = max(0, min_y - margin_px)
    max_x = min(image.GetWidth() - 1, max_x + margin_px)
    max_y = min(image.GetHeight() - 1, max_y + margin_px)

    width = max_x - min_x + 1
    height = max_y - min_y + 1

    return image.GetSubImage(
        wx.Rect(min_x, min_y, width, height)
    )


# =============================================================================
# DIALOG
# =============================================================================

class ExportRasterDialog(wx.Dialog):

    def __init__(self, parent, board_path):
        super().__init__(
            parent,
            title="Експорт шару для лазерної засвітки",
            size=(620, 730),
        )

        self.board_path = os.path.abspath(board_path)

        board = pcbnew.GetBoard()
        self.layer_names = []

        for layer_id in range(pcbnew.PCB_LAYER_ID_COUNT):
            if board.IsLayerEnabled(layer_id):
                self.layer_names.append(
                    board.GetLayerName(layer_id)
                )

        self.InitUI()
        self.Centre()

    # =========================================================================
    # UI
    # =========================================================================

    def InitUI(self):
        panel = wx.Panel(self)
        main = wx.BoxSizer(wx.VERTICAL)

        # ---------------------------------------------------------------------
        # Layer / resolution
        # ---------------------------------------------------------------------

        resolution_box = wx.StaticBoxSizer(
            wx.VERTICAL,
            panel,
            "Шар і роздільна здатність",
        )

        resolution_box.Add(
            wx.StaticText(panel, label="Шар для експорту:"),
            flag=wx.LEFT | wx.TOP,
            border=8,
        )

        self.layer_chooser = wx.ComboBox(
            panel,
            choices=self.layer_names,
            style=wx.CB_READONLY,
        )

        if self.layer_names:
            self.layer_chooser.SetSelection(0)

        resolution_box.Add(
            self.layer_chooser,
            flag=wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM,
            border=8,
        )

        resolution_box.Add(
            wx.StaticText(
                panel,
                label="Роздільна здатність / крок растра:",
            ),
            flag=wx.LEFT | wx.TOP,
            border=8,
        )

        dpi_choices = [
            f"{dpi} DPI / крок {format_mm(step)} мм"
            for dpi, step in DPI_PRESETS
        ]

        self.dpi_chooser = wx.ComboBox(
            panel,
            choices=dpi_choices,
            style=wx.CB_READONLY,
        )

        default_index = 0
        for index, (dpi, _) in enumerate(DPI_PRESETS):
            if dpi == 1270:
                default_index = index
                break

        self.dpi_chooser.SetSelection(default_index)
        self.dpi_chooser.Bind(wx.EVT_COMBOBOX, self.OnDpiChanged)

        resolution_box.Add(
            self.dpi_chooser,
            flag=wx.EXPAND | wx.LEFT | wx.RIGHT,
            border=8,
        )

        self.dpi_info_label = wx.StaticText(panel, label="")
        resolution_box.Add(
            self.dpi_info_label,
            flag=wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP,
            border=8,
        )

        format_row = wx.BoxSizer(wx.HORIZONTAL)
        format_row.Add(
            wx.StaticText(panel, label="Формат:"),
            flag=wx.ALIGN_CENTER_VERTICAL | wx.RIGHT,
            border=8,
        )

        self.format_chooser = wx.ComboBox(
            panel,
            choices=["PNG", "TIFF"],
            style=wx.CB_READONLY,
        )
        self.format_chooser.SetSelection(0)

        format_row.Add(self.format_chooser, proportion=1)

        resolution_box.Add(
            format_row,
            flag=wx.EXPAND | wx.ALL,
            border=8,
        )

        main.Add(
            resolution_box,
            flag=wx.EXPAND | wx.ALL,
            border=10,
        )

        # ---------------------------------------------------------------------
        # Photomask
        # ---------------------------------------------------------------------

        mask_box = wx.StaticBoxSizer(
            wx.VERTICAL,
            panel,
            "Фотошаблон",
        )

        mask_box.Add(
            wx.StaticText(panel, label="Полярність:"),
            flag=wx.LEFT | wx.TOP,
            border=8,
        )

        self.polarity_chooser = wx.ComboBox(
            panel,
            choices=[
                "Чорне на білому",
                "Біле на чорному",
            ],
            style=wx.CB_READONLY,
        )
        self.polarity_chooser.SetSelection(0)

        mask_box.Add(
            self.polarity_chooser,
            flag=wx.EXPAND | wx.LEFT | wx.RIGHT,
            border=8,
        )

        self.invert_check = wx.CheckBox(
            panel,
            label="Додатково інвертувати результат",
        )

        mask_box.Add(
            self.invert_check,
            flag=wx.LEFT | wx.RIGHT | wx.TOP,
            border=8,
        )

        mirror_row = wx.BoxSizer(wx.HORIZONTAL)

        self.mirror_x_check = wx.CheckBox(
            panel,
            label="Mirror X (ліво ↔ право)",
        )
        self.mirror_y_check = wx.CheckBox(
            panel,
            label="Mirror Y (верх ↔ низ)",
        )

        mirror_row.Add(self.mirror_x_check, proportion=1)
        mirror_row.Add(self.mirror_y_check, proportion=1)

        mask_box.Add(
            mirror_row,
            flag=wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP,
            border=8,
        )

        self.binary_check = wx.CheckBox(
            panel,
            label="Жорстке ч/б без сірих пікселів (рекомендовано для лазера)",
        )
        self.binary_check.SetValue(True)

        mask_box.Add(
            self.binary_check,
            flag=wx.LEFT | wx.RIGHT | wx.TOP,
            border=8,
        )

        threshold_row = wx.BoxSizer(wx.HORIZONTAL)
        threshold_row.Add(
            wx.StaticText(panel, label="Поріг ч/б:"),
            flag=wx.ALIGN_CENTER_VERTICAL | wx.RIGHT,
            border=6,
        )

        self.threshold_input = wx.TextCtrl(
            panel,
            value="128",
            size=(70, -1),
        )
        threshold_row.Add(self.threshold_input)
        threshold_row.Add(
            wx.StaticText(panel, label="   (0…255)"),
            flag=wx.ALIGN_CENTER_VERTICAL,
        )

        mask_box.Add(
            threshold_row,
            flag=wx.LEFT | wx.RIGHT | wx.TOP | wx.BOTTOM,
            border=8,
        )

        main.Add(
            mask_box,
            flag=wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM,
            border=10,
        )

        # ---------------------------------------------------------------------
        # Crop
        # ---------------------------------------------------------------------

        crop_box = wx.StaticBoxSizer(
            wx.VERTICAL,
            panel,
            "Обрізка",
        )

        self.crop_chooser = wx.ComboBox(
            panel,
            choices=[
                "По контуру плати (Edge.Cuts) — рекомендовано",
                "По фактичному вмісту шару",
            ],
            style=wx.CB_READONLY,
        )
        self.crop_chooser.SetSelection(0)

        crop_box.Add(
            self.crop_chooser,
            flag=wx.EXPAND | wx.ALL,
            border=8,
        )

        margin_row = wx.BoxSizer(wx.HORIZONTAL)
        margin_row.Add(
            wx.StaticText(panel, label="Поле при crop по вмісту:"),
            flag=wx.ALIGN_CENTER_VERTICAL | wx.RIGHT,
            border=6,
        )

        self.crop_margin_input = wx.TextCtrl(
            panel,
            value="0.0",
            size=(75, -1),
        )
        margin_row.Add(self.crop_margin_input)
        margin_row.Add(
            wx.StaticText(panel, label=" мм"),
            flag=wx.ALIGN_CENTER_VERTICAL,
        )

        crop_box.Add(
            margin_row,
            flag=wx.LEFT | wx.RIGHT | wx.BOTTOM,
            border=8,
        )

        warning = wx.StaticText(
            panel,
            label=(
                "Crop по вмісту змінює початок координат. "
                "Для суміщення шарів краще використовувати Edge.Cuts."
            ),
        )
        warning.Wrap(550)

        crop_box.Add(
            warning,
            flag=wx.LEFT | wx.RIGHT | wx.BOTTOM,
            border=8,
        )

        main.Add(
            crop_box,
            flag=wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM,
            border=10,
        )

        # ---------------------------------------------------------------------
        # CLI
        # ---------------------------------------------------------------------

        cli_box = wx.StaticBoxSizer(
            wx.VERTICAL,
            panel,
            "KiCad CLI",
        )

        cli_box.Add(
            wx.StaticText(panel, label="Шлях до kicad-cli.exe:"),
            flag=wx.LEFT | wx.TOP,
            border=8,
        )

        cli_row = wx.BoxSizer(wx.HORIZONTAL)

        self.cli_path_input = wx.TextCtrl(
            panel,
            value=self.find_kicad_cli(),
        )
        cli_row.Add(
            self.cli_path_input,
            proportion=1,
            flag=wx.EXPAND,
        )

        browse_button = wx.Button(
            panel,
            label="Огляд...",
            size=(80, -1),
        )
        browse_button.Bind(wx.EVT_BUTTON, self.OnBrowseCLI)

        cli_row.Add(
            browse_button,
            flag=wx.LEFT,
            border=5,
        )

        cli_box.Add(
            cli_row,
            flag=wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM,
            border=8,
        )

        main.Add(
            cli_box,
            flag=wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM,
            border=10,
        )

        # ---------------------------------------------------------------------
        # Export
        # ---------------------------------------------------------------------

        export_button = wx.Button(
            panel,
            label="Експортувати фотошаблон",
            size=(-1, 38),
        )
        export_button.Bind(wx.EVT_BUTTON, self.OnExport)

        main.Add(
            export_button,
            flag=wx.ALIGN_CENTER | wx.BOTTOM,
            border=12,
        )

        panel.SetSizer(main)

        self.OnDpiChanged(None)

    # =========================================================================
    # DPI
    # =========================================================================

    def get_selected_dpi(self):
        index = self.dpi_chooser.GetSelection()

        if index == wx.NOT_FOUND or index >= len(DPI_PRESETS):
            raise RuntimeError("Не вибрано DPI.")

        return DPI_PRESETS[index]

    def OnDpiChanged(self, event):
        try:
            dpi, step_mm = self.get_selected_dpi()

            px_010 = 0.10 / step_mm
            px_015 = 0.15 / step_mm
            px_020 = 0.20 / step_mm

            self.dpi_info_label.SetLabel(
                f"1 px = {format_mm(step_mm)} мм    |    "
                f"0.10 мм = {px_010:.2f} px    |    "
                f"0.15 мм = {px_015:.2f} px    |    "
                f"0.20 мм = {px_020:.2f} px"
            )

        except Exception:
            self.dpi_info_label.SetLabel("")

    # =========================================================================
    # CLI search
    # =========================================================================

    def find_kicad_cli(self):
        executable_name = (
            "kicad-cli.exe"
            if sys.platform.startswith("win")
            else "kicad-cli"
        )

        found = shutil.which(executable_name)
        if found:
            return found

        if sys.platform.startswith("win"):
            if sys.executable:
                candidate = os.path.join(
                    os.path.dirname(sys.executable),
                    "kicad-cli.exe",
                )
                if os.path.isfile(candidate):
                    return candidate

            for drive in ("C", "D", "E", "F"):
                for version in ("10.0", "10.1", "9.0", "8.0"):
                    candidate = (
                        f"{drive}:\\Program Files\\KiCad\\"
                        f"{version}\\bin\\kicad-cli.exe"
                    )
                    if os.path.isfile(candidate):
                        return candidate

        return executable_name

    def OnBrowseCLI(self, event):
        with wx.FileDialog(
            self,
            "Виберіть kicad-cli.exe",
            wildcard="kicad-cli.exe|kicad-cli.exe|Усі файли|*.*",
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST,
        ) as dialog:
            if dialog.ShowModal() == wx.ID_CANCEL:
                return

            self.cli_path_input.SetValue(dialog.GetPath())

    # =========================================================================
    # Export wrapper
    # =========================================================================

    def OnExport(self, event):
        try:
            self.OnExportImpl()
        except Exception:
            wx.MessageBox(
                "Помилка експорту:\n\n" + traceback.format_exc(),
                "Помилка",
                wx.OK | wx.ICON_ERROR,
            )

    # =========================================================================
    # Export implementation
    # =========================================================================

    def OnExportImpl(self):
        if self.layer_chooser.GetSelection() == wx.NOT_FOUND:
            raise RuntimeError("Будь ласка, виберіть шар.")

        layer_name = self.layer_chooser.GetStringSelection()

        dpi, step_mm = self.get_selected_dpi()
        fmt = self.format_chooser.GetValue().lower()

        make_binary = self.binary_check.GetValue()

        try:
            threshold = int(self.threshold_input.GetValue())
        except ValueError:
            raise RuntimeError(
                "Поріг ч/б повинен бути цілим числом 0…255."
            )

        if not (0 <= threshold <= 255):
            raise RuntimeError(
                "Поріг ч/б повинен бути в межах 0…255."
            )

        try:
            crop_margin_mm = float(
                self.crop_margin_input.GetValue().replace(",", ".")
            )
        except ValueError:
            raise RuntimeError("Некоректне поле обрізки.")

        if crop_margin_mm < 0:
            raise RuntimeError(
                "Поле обрізки не може бути від'ємним."
            )

        cli_path = self.cli_path_input.GetValue().strip()
        if not cli_path:
            raise RuntimeError("Не задано шлях до kicad-cli.")

        if os.path.isabs(cli_path):
            if not os.path.isfile(cli_path):
                raise RuntimeError(
                    f"kicad-cli не знайдено:\n{cli_path}"
                )
        else:
            resolved = shutil.which(cli_path)
            if not resolved:
                raise RuntimeError(
                    f"Не вдалося знайти '{cli_path}' через PATH."
                )
            cli_path = resolved

        if not hasattr(wx, "BitmapBundle"):
            raise RuntimeError(
                "Ця збірка wxWidgets не має wx.BitmapBundle."
            )

        if not hasattr(wx.BitmapBundle, "FromSVGFile"):
            raise RuntimeError(
                "Ця збірка wxWidgets не підтримує wx.BitmapBundle.FromSVGFile()."
            )

        board_dir = os.path.dirname(self.board_path)
        board_base = os.path.splitext(
            os.path.basename(self.board_path)
        )[0]

        layer_file_part = (
            layer_name
            .replace(".", "_")
            .replace("/", "_")
            .replace("\\", "_")
            .replace(" ", "_")
        )

        # Тепер SVG теж пишемо в папку проєкту і не видаляємо
        svg_file_name = f"{board_base}_{layer_file_part}.svg"
        svg_file_path = os.path.join(board_dir, svg_file_name)

        raster_file_name = f"{board_base}_{layer_file_part}.{fmt}"
        raster_file_path = os.path.join(board_dir, raster_file_name)

        white_on_black = (
            self.polarity_chooser.GetSelection() == 1
        )

        extra_invert = self.invert_check.GetValue()

        invert_output = bool(white_on_black) ^ bool(extra_invert)

        mirror_x = self.mirror_x_check.GetValue()
        mirror_y = self.mirror_y_check.GetValue()

        crop_to_layer = (
            self.crop_chooser.GetSelection() == 1
        )

        # ---------------------------------------------------------
        # 1. PCB -> SVG
        # ---------------------------------------------------------

        if os.path.exists(svg_file_path):
            try:
                os.remove(svg_file_path)
            except Exception:
                pass

        args = [
            cli_path,
            "pcb",
            "export",
            "svg",
            "--mode-single",
            "--fit-page-to-board",
            "--exclude-drawing-sheet",
            "--scale", "1",
            "--black-and-white",
            "--drill-shape-opt", "0",
            "-l", layer_name,
            "-o", svg_file_path,
            self.board_path,
        ]

        creationflags = 0
        if sys.platform.startswith("win"):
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
                "kicad-cli не завершив експорт за 30 секунд."
            )

        if result.returncode != 0:
            raise RuntimeError(
                "KiCad не зміг створити SVG.\n\n"
                f"{result.stderr}\n{result.stdout}"
            )

        if not os.path.isfile(svg_file_path):
            raise RuntimeError(
                "KiCad не створив SVG-файл."
            )

        # ---------------------------------------------------------
        # 2. Read SVG physical size
        # ---------------------------------------------------------

        width_in, height_in = get_svg_size_inches(svg_file_path)

        pixel_width = max(1, int(round(width_in * dpi)))
        pixel_height = max(1, int(round(height_in * dpi)))

        total_pixels = pixel_width * pixel_height

        if pixel_width > 100000 or pixel_height > 100000:
            raise RuntimeError(
                f"Растр виходить занадто великим:\n{pixel_width} × {pixel_height} px"
            )

        if total_pixels > 300_000_000:
            raise RuntimeError(
                "Растр виходить занадто великим:\n\n"
                f"{pixel_width} × {pixel_height} px\n"
                f"{total_pixels / 1_000_000:.1f} Мп\n\n"
                "Виберіть менший DPI."
            )

        # ---------------------------------------------------------
        # 3. SVG -> Bitmap
        # ---------------------------------------------------------

        target_size = wx.Size(pixel_width, pixel_height)

        bundle = wx.BitmapBundle.FromSVGFile(
            svg_file_path,
            target_size,
        )

        if not bundle.IsOk():
            raise RuntimeError(
                "wxWidgets не зміг завантажити SVG."
            )

        bitmap = bundle.GetBitmap(target_size)

        if not bitmap.IsOk():
            raise RuntimeError(
                "wxWidgets не зміг растеризувати SVG."
            )

        image = bitmap.ConvertToImage()

        if not image.IsOk():
            raise RuntimeError(
                "Не вдалося створити wx.Image."
            )

        # ---------------------------------------------------------
        # 4. Processing
        # ---------------------------------------------------------

        image, bbox = process_image(
            image=image,
            make_binary=make_binary,
            threshold=threshold,
            invert_output=invert_output,
        )

        # ---------------------------------------------------------
        # 5. Crop
        # ---------------------------------------------------------

        if crop_to_layer:
            margin_px = int(round(crop_margin_mm / step_mm))
            image = crop_to_content(image, bbox, margin_px)

        # ---------------------------------------------------------
        # 6. Mirror
        # ---------------------------------------------------------

        if mirror_x:
            image = image.Mirror(True)

        if mirror_y:
            image = image.Mirror(False)

        # ---------------------------------------------------------
        # 7. Save raster
        # ---------------------------------------------------------

        if os.path.exists(raster_file_path):
            try:
                os.remove(raster_file_path)
            except Exception:
                pass

        if fmt == "png":
            if not image.SaveFile(
                raster_file_path,
                wx.BITMAP_TYPE_PNG,
            ):
                raise RuntimeError(
                    "Не вдалося зберегти PNG."
                )

            set_png_dpi(raster_file_path, dpi)

        elif fmt == "tiff":
            if hasattr(wx, "IMAGE_OPTION_RESOLUTIONUNIT"):
                image.SetOption(
                    wx.IMAGE_OPTION_RESOLUTIONUNIT,
                    wx.IMAGE_RESOLUTION_INCHES,
                )

            if hasattr(wx, "IMAGE_OPTION_RESOLUTION"):
                image.SetOption(
                    wx.IMAGE_OPTION_RESOLUTION,
                    dpi,
                )

            if hasattr(wx, "IMAGE_OPTION_RESOLUTIONX"):
                image.SetOption(
                    wx.IMAGE_OPTION_RESOLUTIONX,
                    dpi,
                )

            if hasattr(wx, "IMAGE_OPTION_RESOLUTIONY"):
                image.SetOption(
                    wx.IMAGE_OPTION_RESOLUTIONY,
                    dpi,
                )

            if not image.SaveFile(
                raster_file_path,
                wx.BITMAP_TYPE_TIFF,
            ):
                raise RuntimeError(
                    "Не вдалося зберегти TIFF."
                )

        else:
            raise RuntimeError(
                f"Непідтримуваний формат: {fmt}"
            )

        # ---------------------------------------------------------
        # 8. Final info
        # ---------------------------------------------------------

        final_width_px = image.GetWidth()
        final_height_px = image.GetHeight()

        final_width_mm = final_width_px * step_mm
        final_height_mm = final_height_px * step_mm

        polarity_text = (
            "біле на чорному"
            if invert_output
            else "чорне на білому"
        )

        mirror_parts = []
        if mirror_x:
            mirror_parts.append("X")
        if mirror_y:
            mirror_parts.append("Y")

        mirror_text = ", ".join(mirror_parts) if mirror_parts else "немає"

        crop_text = (
            "по вмісту шару"
            if crop_to_layer
            else "по Edge.Cuts"
        )

        wx.MessageBox(
            "Фотошаблон успішно експортовано!\n\n"
            f"Шар: {layer_name}\n"
            f"DPI: {dpi}\n"
            f"Крок растра: {format_mm(step_mm)} мм/px\n\n"
            f"Розмір: {final_width_px} × {final_height_px} px\n"
            f"Фізичний розмір: {final_width_mm:.3f} × {final_height_mm:.3f} мм\n\n"
            f"Полярність: {polarity_text}\n"
            f"Mirror: {mirror_text}\n"
            f"Crop: {crop_text}\n"
            f"Жорстке ч/б: {'так' if make_binary else 'ні'}\n\n"
            f"SVG:\n{svg_file_path}\n\n"
            f"Растр:\n{raster_file_path}",
            "Готово",
            wx.OK | wx.ICON_INFORMATION,
        )

        self.Close()


# =============================================================================
# ACTION PLUGIN
# =============================================================================

class ExportRasterPlugin(pcbnew.ActionPlugin):

    def defaults(self):
        self.name = "Експорт шару для лазерної засвітки"
        self.category = "Manufacturing"
        self.description = (
            "Експортує шар PCB у SVG + PNG/TIFF "
            "із заданим кроком, DPI, полярністю та mirror."
        )
        self.show_toolbar_button = True

    def Run(self):
        board = pcbnew.GetBoard()
        board_path = board.GetFileName()

        if not board_path:
            wx.MessageBox(
                "Будь ласка, збережіть плату перед експортом.",
                "Помилка",
                wx.OK | wx.ICON_ERROR,
            )
            return

        dialog = ExportRasterDialog(None, board_path)
        dialog.ShowModal()
        dialog.Destroy()


ExportRasterPlugin().register()