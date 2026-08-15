# KiCad Laser Layer Raster Exporter

![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)

A KiCad Action Plugin for exporting individual PCB layers to **SVG, PNG, or TIFF** at a controlled physical raster pitch.

The plugin is primarily intended for **PCB photolithography and direct laser exposure**, where a predictable relationship between image pixels and real-world millimeters is more useful than an arbitrary image resolution.

Tested with **KiCad 10.0.5**.

---

## Features

- Export any enabled KiCad PCB layer
- Export through KiCad's own `kicad-cli`
- Keep the generated **SVG** next to the project for visual inspection
- Raster export to **PNG** or **TIFF**
- Select from predefined DPI values that correspond to convenient metric raster steps
- Black-on-white or white-on-black output
- Optional image inversion
- Horizontal and vertical mirroring
- Hard black/white thresholding for laser exposure
- Crop to the PCB outline (`Edge.Cuts`) or actual layer content
- Optional crop margin
- PNG DPI metadata is written to the exported file
- TIFF resolution metadata is set when supported
- No external `wx.svg`, Pillow, ImageMagick, or Inkscape dependency is required

---

## Why Metric-Friendly DPI Values?

For laser exposure, the physical raster step is often more important than the DPI number itself.

The relationship is:

```text
step_mm = 25.4 / DPI
```

The plugin provides presets that result in convenient metric steps:

| DPI | Raster step | Pixels across a 0.10 mm trace |
|---:|---:|---:|
| 254 | 0.100 mm/px | 1 px |
| 508 | 0.050 mm/px | 2 px |
| 635 | 0.040 mm/px | 2.5 px |
| 1016 | 0.025 mm/px | 4 px |
| 1270 | 0.020 mm/px | 5 px |
| 2032 | 0.0125 mm/px | 8 px |
| 2540 | 0.010 mm/px | 10 px |

The default setting is:

```text
1270 DPI / 0.020 mm per pixel
```

This is a useful starting point for fine PCB work while keeping raster sizes manageable.

> Higher DPI does not automatically mean higher real-world resolution. The practical limit is also affected by laser spot size, optics, mechanical positioning accuracy, scan speed, laser turn-on/turn-off latency, photoresist, and development process.

---

## Output

If the board file is:

```text
MyBoard.kicad_pcb
```

and `F.Cu` is exported, the plugin creates:

```text
MyBoard_F_Cu.svg
MyBoard_F_Cu.png
```

or:

```text
MyBoard_F_Cu.svg
MyBoard_F_Cu.tiff
```

Files are written directly into the PCB project directory.

The SVG file is intentionally preserved so the vector output from KiCad can be inspected independently from the rasterization step.

---

## Requirements

- KiCad 10.x
- KiCad PCB Editor
- `kicad-cli`
- Python/wxPython environment bundled with KiCad

No additional Python packages are required.

The plugin does **not** depend on:

- `wx.svg`
- Pillow
- CairoSVG
- ImageMagick
- Inkscape

SVG rasterization is performed through `wx.BitmapBundle.FromSVGFile()`.

---

## Installation

### Windows

Copy the plugin Python file into your KiCad user plugin directory.

For KiCad 10 this is typically:

```text
C:\Users\<USERNAME>\Documents\KiCad\10.0\scripting\plugins\
```

For example:

```text
C:\Users\<USERNAME>\Documents\KiCad\10.0\scripting\plugins\export_raster_plugin.py
```

Then restart the KiCad PCB Editor.

The plugin should appear in the **External Plugins / Action Plugins** menu and may also expose a toolbar button.

### Other platforms

Place the plugin file in the KiCad user `scripting/plugins` directory for your installation, then restart PCB Editor.

---

## Usage

1. Open a `.kicad_pcb` file in KiCad PCB Editor.
2. Save the board before exporting.
3. Launch **Export Layer for Laser Exposure** from the Action Plugins menu or toolbar.
4. Select the PCB layer.
5. Select the required DPI / metric raster step.
6. Choose PNG or TIFF.
7. Configure photomask options if required:
   - polarity
   - invert
   - Mirror X
   - Mirror Y
   - hard black/white threshold
8. Select the crop mode.
9. Click **Export Photomask**.

The plugin first asks KiCad to generate a monochrome SVG and then rasterizes that SVG at the requested physical resolution.

---

## Photomask Options

### Polarity

Two output modes are available:

```text
Black on white
White on black
```

An additional **Invert** option is provided for quickly reversing the final image.

The required polarity depends on the photoresist and exposure process being used.

### Mirror X / Mirror Y

The resulting raster can be mirrored after rendering.

This is useful when a photomask must be flipped before being placed against the PCB or when exposing a board from the opposite side.

- **Mirror X** — left ↔ right
- **Mirror Y** — top ↔ bottom

### Hard Black/White Mode

For laser exposure, antialiased gray pixels are often undesirable.

When **Hard black/white** is enabled, the raster is reduced to two levels:

```text
0   = black
255 = white
```

The threshold can be adjusted from `0` to `255`.

Default:

```text
128
```

This produces a deterministic binary raster suitable for software that directly interprets image pixels as laser exposure commands.

---

## Crop Modes

### PCB Outline / Edge.Cuts

This is the recommended mode for manufacturing.

The output coordinate frame remains tied to the PCB outline, which is important when several layers must line up with each other.

### Layer Content

The raster can also be cropped to the actual visible content of the selected layer.

An optional margin can be specified in millimeters.

> Cropping to layer content changes the image origin. Do not use it when several independently exported layers must share exactly the same coordinate system.

---

## KiCad SVG Export Pipeline

The plugin uses KiCad's own CLI export pipeline instead of attempting to interpret `.kicad_pcb` geometry directly.

```text
.kicad_pcb
    |
    v
kicad-cli pcb export svg
    |
    v
SVG
    |
    v
wx.BitmapBundle
    |
    v
PNG / TIFF
```

This allows KiCad itself to handle PCB plotting while the plugin controls final raster resolution and photomask processing.

---

## Inspecting the SVG

The generated SVG is deliberately kept in the project directory.

If a PNG/TIFF appears incorrect, open the corresponding SVG in a web browser or vector graphics viewer.

This helps determine whether an issue originates from:

1. KiCad's SVG plot output, or
2. the raster conversion / image processing stage.

This is especially useful when debugging copper zones, clearances, pads, or unusual layer content.

---

## Accuracy and Laser Resolution

The selected pixel pitch describes only the **digital raster grid**.

For example:

```text
2540 DPI = 0.010 mm/px
```

does not necessarily mean that the machine can resolve 10 µm features.

Actual PCB exposure resolution is affected by:

- laser spot diameter
- focus quality
- optical aberrations
- X/Y positioning accuracy
- belt/screw backlash
- vibration
- scan velocity
- PWM frequency
- laser driver latency
- laser turn-on delay
- laser turn-off delay
- photoresist sensitivity
- exposure dose
- development process
- copper etching process

For best results, characterize the complete machine using a dedicated test pattern rather than relying only on theoretical stepper resolution.

---

## Recommended Test Pattern

Before attempting fine-pitch PCB production, expose a test board containing lines and spaces such as:

```text
0.05 mm
0.075 mm
0.10 mm
0.125 mm
0.15 mm
0.20 mm
```

Test several scan speeds and exposure levels.

It is also useful to compare patterns scanned in opposite directions. A direction-dependent edge shift can reveal laser turn-on/turn-off latency or mechanical errors.

---

## Notes

- `Edge.Cuts` crop is recommended when exporting multiple aligned PCB layers.
- `1270 DPI / 0.020 mm` is a practical starting point for laser exposure.
- `2540 DPI / 0.010 mm` produces much larger images and significantly increases RAM usage.
- A 0.10 mm trace is only 2 pixels wide at 508 DPI, but 10 pixels wide at 2540 DPI.
- Keep the generated SVG files while tuning the workflow; they are useful for diagnosing rendering issues.

---

## Known Limitations

- Rasterization depends on the SVG renderer available in the wxWidgets build bundled with KiCad.
- Extremely high DPI values can require hundreds of megabytes of RAM.
- The plugin does not compensate for physical laser spot size or exposure width.
- Laser timing compensation is outside the scope of the exporter.
- Crop-to-content should not be used when exact alignment between independently exported layers is required.

---

## Roadmap

Possible future improvements:

- automatic mirroring for bottom copper layers
- custom user-defined raster pitch
- presets for different laser machines
- automatic laser spot compensation
- configurable exposure expansion/shrink compensation
- multi-layer batch export
- registration marks
- calibration/test-pattern generator
- optional direct output for raster-scanning firmware

---

## Contributing

Bug reports, test results, and pull requests are welcome.

When reporting rendering problems, please include:

- KiCad version
- operating system
- selected layer
- DPI preset
- generated SVG
- generated PNG/TIFF
- screenshot of the layer in PCB Editor

Keeping both the SVG and raster output makes rendering issues much easier to reproduce.

---

## License

This project is licensed under the **MIT License**.

You are free to use, copy, modify, merge, publish, distribute, sublicense, and sell copies of the software, including for commercial purposes, provided that the original copyright notice and MIT license notice are preserved in copies or substantial portions of the software.

See the [`LICENSE`](LICENSE) file for the full license text.

Copyright © 2026 Yaroslav Yanush.
