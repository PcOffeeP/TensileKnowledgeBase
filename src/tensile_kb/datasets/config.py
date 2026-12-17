from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, model_validator

from tensile_kb.audit import _has_private_path
from tensile_kb.domain.enums import (
    CurveRuleStatus,
    DataModality,
    DatasetOrigin,
    StrainMethod,
    StressConvention,
)
from tensile_kb.domain.models import SHA256_HEX_PATTERN, ContractBase


class ColumnMapping(ContractBase):
    source_column: str
    value_type: Literal["float", "int", "str"] = "float"
    scale: float = 1.0
    required: bool = True

    @model_validator(mode="after")
    def nonzero(self):
        if self.scale == 0:
            raise ValueError("scale must be nonzero")
        return self


class DatasetConfig(ContractBase):
    dataset_id: str = Field(min_length=1, pattern=r"^[\w.-]+$")
    name: str = Field(min_length=1)
    origin: DatasetOrigin
    source_uri: str
    license_note: str | None = None
    citation: str | None = None
    material_class: str = Field(min_length=1)
    file_format: Literal["csv", "xlsx"] = "csv"
    sheet_name: str | None = None
    header_row: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def portable(self):
        if self.dataset_id in {".", ".."} or _has_private_path(self.model_dump(mode="json")):
            raise ValueError("non-portable dataset config")
        if self.origin == DatasetOrigin.SYNTHETIC_GEOMETRY:
            raise ValueError("synthetic geometry is video only")
        return self


class ScalarDatasetConfig(DatasetConfig):
    source_doi: str | None = None
    material_grade_column: str | None = None
    row_id_column: str | None = None
    process_param_columns: dict[str, ColumnMapping] = Field(min_length=1)
    metric_columns: dict[str, ColumnMapping] = Field(min_length=1)


class ChannelColumnSpec(ContractBase):
    source_column: str
    unit: str


class CurveColumnsConfig(ContractBase):
    time_s: ChannelColumnSpec | None = None
    load_n: ChannelColumnSpec | None = None
    displacement_mm: ChannelColumnSpec | None = None
    strain: ChannelColumnSpec | None = None
    stress_mpa: ChannelColumnSpec | None = None

    @model_validator(mode="after")
    def primary(self):
        if not (self.load_n or self.stress_mpa):
            raise ValueError("load or stress column required")
        return self


class FractureConfirmationSpec(ContractBase):
    """逐试样独立断裂证据绑定：同时锁死相对路径、源文件字节 SHA-256 与工作表名."""

    source_file_rel: str = Field(min_length=1)
    file_sha256: str = Field(pattern=SHA256_HEX_PATTERN)
    source_sheet: str | None = None


class CurveExtractionConfig(ContractBase):
    strain_range: tuple[float, float] | None = None
    min_fit_points: int = Field(default=5, ge=2)
    min_linear_r2: float = Field(default=0.98, ge=0, le=1)
    load_drop_min_ratio: float = Field(default=0.05, gt=0, le=1)
    pre_peak_slip_drop_ratio: float = Field(default=0.15, gt=0, le=1)
    fracture_confirmations: list[FractureConfirmationSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def interval(self):
        if self.strain_range and not 0 <= self.strain_range[0] < self.strain_range[1]:
            raise ValueError("invalid strain interval")
        return self


class CurveDatasetConfig(DatasetConfig):
    origin: Literal[DatasetOrigin.PUBLIC_DATASET] = DatasetOrigin.PUBLIC_DATASET
    data_modality: Literal[DataModality.PUBLIC_CURVE_ONLY] = DataModality.PUBLIC_CURVE_ONLY
    material_grade: str | None = None
    standard_code: str | None = None
    rule_status: CurveRuleStatus = CurveRuleStatus.EXTRACTED_DESCRIPTIVE
    stress_convention: StressConvention
    strain_method: StrainMethod
    file_glob: str = "**/*.csv"
    columns: CurveColumnsConfig
    cross_section_area_mm2: float | None = Field(default=None, gt=0)
    extraction: CurveExtractionConfig = Field(default_factory=CurveExtractionConfig)

    @model_validator(mode="after")
    def mechanics(self):
        if self.strain_method == StrainMethod.NONE:
            raise ValueError("strain_method cannot be none")
        if self.stress_convention == StressConvention.LOAD_ONLY:
            if not self.columns.load_n:
                raise ValueError("load_only requires a mapped load_n column")
            if self.columns.stress_mpa is not None:
                raise ValueError("load_only forbids mapping a stress_mpa column")
            if self.cross_section_area_mm2 is not None:
                raise ValueError("load_only forbids cross_section_area_mm2 stress derivation")
        elif not self.columns.stress_mpa and (
            self.stress_convention != StressConvention.ENGINEERING
            or self.cross_section_area_mm2 is None
        ):
            raise ValueError(
                "constant cross_section_area_mm2 can only derive engineering stress; "
                "true/unknown stress conventions require an explicit stress_mpa column"
            )
        if Path(self.file_glob).is_absolute() or ".." in Path(self.file_glob).parts:
            raise ValueError("file_glob must stay within input directory")
        return self


def load_scalar_dataset_config(path: Path) -> ScalarDatasetConfig:
    return ScalarDatasetConfig.model_validate(yaml.safe_load(path.read_bytes()))


def load_curve_dataset_config(path: Path) -> CurveDatasetConfig:
    return CurveDatasetConfig.model_validate(yaml.safe_load(path.read_bytes()))
