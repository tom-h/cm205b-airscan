"""eSCL capability profiles, request validation and status serialization."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .config import ServiceConfig
from .geometry import RGB300_A4_REGION, ScanRegion
from .preview import SUPPORTED_PREVIEW_FORMATS
from .raster import (
    SUPPORTED_RGB300_A4_FORMATS,
    SUPPORTED_RGB600_A4_FORMATS,
    SUPPORTED_TEXT300_FORMATS,
    TEXT_THRESHOLD_DEFAULT,
    TEXT_THRESHOLD_MAX,
    TEXT_THRESHOLD_MIN,
)

if TYPE_CHECKING:
    from .jobs import JobStatus, ScannerStatus


ESCL_NAMESPACE = "http://schemas.hp.com/imaging/escl/2011/05/03"


PWG_NAMESPACE = "http://www.pwg.org/schemas/2010/12/sm"


def _xml(local_name: str, namespace: str = ESCL_NAMESPACE) -> ET.Element:
    return ET.Element(f"{{{namespace}}}{local_name}")


def _capabilities(
    config: ServiceConfig,
    *,
    preview_enabled: bool = False,
    text_enabled: bool = False,
    rgb600_enabled: bool = False,
    uuid: str | None = None,
) -> bytes:
    ET.register_namespace("scan", ESCL_NAMESPACE)
    ET.register_namespace("pwg", PWG_NAMESPACE)
    root = _xml("ScannerCapabilities")
    ET.SubElement(root, f"{{{PWG_NAMESPACE}}}Version").text = "2.0"
    ET.SubElement(root, f"{{{PWG_NAMESPACE}}}MakeAndModel").text = config.display_name
    if uuid is not None:
        ET.SubElement(root, f"{{{ESCL_NAMESPACE}}}UUID").text = uuid
    platen = ET.SubElement(root, f"{{{ESCL_NAMESPACE}}}Platen")
    caps = ET.SubElement(platen, f"{{{ESCL_NAMESPACE}}}PlatenInputCaps")
    ET.SubElement(caps, f"{{{ESCL_NAMESPACE}}}MinWidth").text = "1"
    ET.SubElement(caps, f"{{{ESCL_NAMESPACE}}}MaxWidth").text = "2480"
    ET.SubElement(caps, f"{{{ESCL_NAMESPACE}}}MinHeight").text = "1"
    ET.SubElement(caps, f"{{{ESCL_NAMESPACE}}}MaxHeight").text = "3508"
    ET.SubElement(caps, f"{{{ESCL_NAMESPACE}}}MaxScanRegions").text = "1"
    profiles = ET.SubElement(caps, f"{{{ESCL_NAMESPACE}}}SettingProfiles")
    supported_resolutions = (75, 300) if preview_enabled and not rgb600_enabled else (300,)
    supported_formats = (
        SUPPORTED_PREVIEW_FORMATS if preview_enabled else SUPPORTED_RGB300_A4_FORMATS
    )
    profile = ET.SubElement(profiles, f"{{{ESCL_NAMESPACE}}}SettingProfile")
    modes = ET.SubElement(profile, f"{{{ESCL_NAMESPACE}}}ColorModes")
    ET.SubElement(modes, f"{{{ESCL_NAMESPACE}}}ColorMode").text = "RGB24"
    ET.SubElement(modes, f"{{{ESCL_NAMESPACE}}}ColorMode").text = "Grayscale8"
    formats = ET.SubElement(profile, f"{{{ESCL_NAMESPACE}}}DocumentFormats")
    for document_format in supported_formats:
        ET.SubElement(formats, f"{{{PWG_NAMESPACE}}}DocumentFormat").text = document_format
    resolutions = ET.SubElement(profile, f"{{{ESCL_NAMESPACE}}}SupportedResolutions")
    discrete = ET.SubElement(resolutions, f"{{{ESCL_NAMESPACE}}}DiscreteResolutions")
    for dpi in supported_resolutions:
        resolution = ET.SubElement(discrete, f"{{{ESCL_NAMESPACE}}}DiscreteResolution")
        ET.SubElement(resolution, f"{{{ESCL_NAMESPACE}}}XResolution").text = str(dpi)
        ET.SubElement(resolution, f"{{{ESCL_NAMESPACE}}}YResolution").text = str(dpi)
    colour_resolutions = ((75,) if preview_enabled else ()) + (300, 600)
    if rgb600_enabled:
        color_profile = ET.Element(f"{{{ESCL_NAMESPACE}}}SettingProfile")
        color_modes = ET.SubElement(color_profile, f"{{{ESCL_NAMESPACE}}}ColorModes")
        ET.SubElement(color_modes, f"{{{ESCL_NAMESPACE}}}ColorMode").text = "RGB24"
        color_formats = ET.SubElement(color_profile, f"{{{ESCL_NAMESPACE}}}DocumentFormats")
        for document_format in SUPPORTED_RGB300_A4_FORMATS:
            ET.SubElement(
                color_formats, f"{{{PWG_NAMESPACE}}}DocumentFormat"
            ).text = document_format
        supported = ET.SubElement(color_profile, f"{{{ESCL_NAMESPACE}}}SupportedResolutions")
        discrete = ET.SubElement(supported, f"{{{ESCL_NAMESPACE}}}DiscreteResolutions")
        for dpi in colour_resolutions:
            resolution = ET.SubElement(discrete, f"{{{ESCL_NAMESPACE}}}DiscreteResolution")
            for axis in ("XResolution", "YResolution"):
                ET.SubElement(resolution, f"{{{ESCL_NAMESPACE}}}{axis}").text = str(dpi)
        profiles.insert(0, color_profile)
    if text_enabled:
        text_profile = ET.SubElement(profiles, f"{{{ESCL_NAMESPACE}}}SettingProfile")
        text_modes = ET.SubElement(text_profile, f"{{{ESCL_NAMESPACE}}}ColorModes")
        for color_mode in ("RGB24", "Grayscale8", "BlackAndWhite1"):
            ET.SubElement(text_modes, f"{{{ESCL_NAMESPACE}}}ColorMode").text = color_mode
        text_formats = ET.SubElement(text_profile, f"{{{ESCL_NAMESPACE}}}DocumentFormats")
        for document_format in SUPPORTED_TEXT300_FORMATS:
            ET.SubElement(text_formats, f"{{{PWG_NAMESPACE}}}DocumentFormat").text = document_format
        binary_renderings = ET.SubElement(text_profile, f"{{{ESCL_NAMESPACE}}}BinaryRenderings")
        ET.SubElement(
            binary_renderings,
            f"{{{ESCL_NAMESPACE}}}BinaryRendering",
            {f"{{{ESCL_NAMESPACE}}}default": "true"},
        ).text = "Threshold"
        text_resolutions = ET.SubElement(text_profile, f"{{{ESCL_NAMESPACE}}}SupportedResolutions")
        text_discrete = ET.SubElement(text_resolutions, f"{{{ESCL_NAMESPACE}}}DiscreteResolutions")
        text_resolution = ET.SubElement(text_discrete, f"{{{ESCL_NAMESPACE}}}DiscreteResolution")
        ET.SubElement(text_resolution, f"{{{ESCL_NAMESPACE}}}XResolution").text = "300"
        ET.SubElement(text_resolution, f"{{{ESCL_NAMESPACE}}}YResolution").text = "300"
        threshold_support = ET.SubElement(root, f"{{{ESCL_NAMESPACE}}}ThresholdSupport")
        for name, value in (
            ("Min", str(TEXT_THRESHOLD_MIN)),
            ("Max", str(TEXT_THRESHOLD_MAX)),
            ("Normal", str(TEXT_THRESHOLD_DEFAULT)),
            ("Step", "1"),
        ):
            ET.SubElement(threshold_support, f"{{{ESCL_NAMESPACE}}}{name}").text = value
        # sane-airscan currently keeps only the last setting profile. Keep the
        # complete accepted RGB/greyscale profile last so adding Text cannot
        # remove its preview, format or resolution options.
        profiles.remove(profile)
        profiles.append(profile)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _job_info(job: JobStatus) -> ET.Element:
    info = _xml("JobInfo")
    job_path = f"/eSCL/ScanJobs/{job.job_id}"
    ET.SubElement(info, f"{{{PWG_NAMESPACE}}}JobUri").text = job_path
    ET.SubElement(info, f"{{{PWG_NAMESPACE}}}JobUuid").text = job.job_id
    ET.SubElement(info, f"{{{ESCL_NAMESPACE}}}Age").text = "0"
    completed = job.state == "Completed"
    ET.SubElement(info, f"{{{PWG_NAMESPACE}}}ImagesCompleted").text = "1" if completed else "0"
    ET.SubElement(info, f"{{{PWG_NAMESPACE}}}ImagesToTransfer").text = (
        "1" if job.has_document else "0"
    )
    ET.SubElement(info, f"{{{PWG_NAMESPACE}}}JobState").text = job.state
    reasons = ET.SubElement(info, f"{{{PWG_NAMESPACE}}}JobStateReasons")
    if completed:
        reason = "JobCompletedSuccessfully"
    elif job.state == "Canceled":
        reason = "JobCanceledByUser"
    elif job.state == "Aborted":
        reason = "JobCompletedWithErrors"
    else:
        reason = "JobScanning"
    ET.SubElement(reasons, f"{{{PWG_NAMESPACE}}}JobStateReason").text = reason
    return info


def _status(status: ScannerStatus) -> bytes:
    root = _xml("ScannerStatus")
    ET.SubElement(root, f"{{{PWG_NAMESPACE}}}Version").text = "2.0"
    scanner_state = "Processing" if status.device_owned else "Idle"
    ET.SubElement(root, f"{{{PWG_NAMESPACE}}}State").text = scanner_state
    if status.jobs:
        items = ET.SubElement(root, f"{{{ESCL_NAMESPACE}}}Jobs")
        for job in status.jobs:
            items.append(_job_info(job))
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


@dataclass(frozen=True)
class _AcceptedScanSettings:
    document_format: str
    output_resolution: int
    region: ScanRegion
    color_mode: str
    threshold: int | None = None


def _supported_scan_settings(
    document: bytes,
    *,
    preview_enabled: bool,
    text_enabled: bool = False,
    rgb600_enabled: bool = False,
) -> _AcceptedScanSettings | None:
    try:
        root = ET.fromstring(document)
    except ET.ParseError:
        return None
    escl = f"{{{ESCL_NAMESPACE}}}"
    pwg = f"{{{PWG_NAMESPACE}}}"

    def values(*tags: str) -> list[str]:
        return [(element.text or "").strip() for element in root.iter() if element.tag in tags]

    def one_value(*tags: str) -> str | None:
        matches = values(*tags)
        return matches[0] if len(matches) == 1 else None

    document_format = one_value(f"{escl}DocumentFormatExt", f"{pwg}DocumentFormat")
    color_mode = one_value(f"{escl}ColorMode")
    common_settings_are_supported = (
        root.tag == f"{escl}ScanSettings"
        and one_value(f"{escl}InputSource", f"{pwg}InputSource") == "Platen"
        and color_mode
        in (
            "RGB24",
            "Grayscale8",
            *(("BlackAndWhite1",) if text_enabled else ()),
        )
    )
    if not common_settings_are_supported:
        return None
    resolution = one_value(f"{escl}XResolution")
    if resolution != one_value(f"{escl}YResolution"):
        return None
    region_units = [
        (element.text or "").strip()
        for element in root.iter()
        if element.tag == f"{pwg}ContentRegionUnits"
    ]
    if len(region_units) > 1 or (
        region_units
        and region_units[0]
        not in (
            "scan:ThreeHundredthsOfInches",
            "escl:ThreeHundredthsOfInches",
            "ThreeHundredthsOfInches",
        )
    ):
        return None
    geometry_values = tuple(
        one_value(f"{pwg}{name}") for name in ("XOffset", "YOffset", "Width", "Height")
    )
    if any(
        value is None or not value.isascii() or not value.isdecimal() for value in geometry_values
    ):
        return None
    try:
        parsed_geometry = tuple(int(value) for value in geometry_values if value is not None)
        region = ScanRegion(*parsed_geometry)
    except ValueError:
        return None
    binary_rendering_values = values(f"{escl}BinaryRendering")
    threshold_values = values(f"{escl}Threshold")
    threshold: int | None = None
    if color_mode == "BlackAndWhite1":
        if resolution != "300" or document_format not in SUPPORTED_TEXT300_FORMATS:
            return None
        if len(binary_rendering_values) > 1 or (
            binary_rendering_values and binary_rendering_values[0] != "Threshold"
        ):
            return None
        if not threshold_values:
            threshold = TEXT_THRESHOLD_DEFAULT
        elif len(threshold_values) != 1:
            return None
        else:
            threshold_text = threshold_values[0]
            if not threshold_text.isascii() or not threshold_text.isdecimal():
                return None
            try:
                threshold = int(threshold_text)
            except ValueError:
                return None
        if not TEXT_THRESHOLD_MIN <= threshold <= TEXT_THRESHOLD_MAX:
            return None
    elif binary_rendering_values or threshold_values:
        return None
    if (
        preview_enabled
        and resolution == "75"
        and (color_mode == "RGB24" or not rgb600_enabled)
        and document_format in SUPPORTED_PREVIEW_FORMATS
        and region == RGB300_A4_REGION
    ):
        return _AcceptedScanSettings(document_format, 75, region, color_mode)
    if (
        rgb600_enabled
        and resolution == "600"
        and document_format in SUPPORTED_RGB600_A4_FORMATS
        and color_mode == "RGB24"
    ):
        return _AcceptedScanSettings(document_format, 600, region, color_mode)
    if resolution == "300" and document_format in SUPPORTED_RGB300_A4_FORMATS:
        if color_mode == "BlackAndWhite1":
            return _AcceptedScanSettings(document_format, 300, region, color_mode, threshold)
        return _AcceptedScanSettings(document_format, 300, region, color_mode)
    return None
