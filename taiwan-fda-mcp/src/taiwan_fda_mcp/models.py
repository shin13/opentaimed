# path: src/taiwan_fda_mcp/models.py
# brief: Shared Pydantic models for drug-license metadata, insert content, and citations.

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class DrugLicense(BaseModel):
    """One row from data.fda.gov.tw Dataset 37 (未註銷藥品許可證資料集)."""

    license_no: str = Field(description="許可證字號, e.g. 衛署藥輸字第021571號")
    name_zh: str = Field(description="中文品名")
    name_en: str = Field(description="英文品名")
    indication: str = Field(default="", description="適應症")
    form: str = Field(default="", description="劑型")
    ingredient: str = Field(default="", description="主成分略述")
    applicant: str = Field(default="", description="申請商名稱")
    manufacturer: str = Field(default="", description="製造商名稱")
    country: str = Field(default="", description="製造廠國別 (manufacturing-site country)")
    drug_class: str | None = Field(default=None, description="藥品類別")
    cancel_status: str = Field(default="", description="註銷狀態 (空字串表有效)")
    valid_until: str = Field(default="", description="有效日期 YYYY/MM/DD")
    last_change_date: str = Field(default="", description="異動日期 YYYY/MM/DD")


class DrugAppearance(BaseModel):
    """One row from data.fda.gov.tw Dataset 42 (藥品外觀資料集)."""

    license_no: str = Field(description="許可證字號, e.g. 內衛成製字第000075號")
    name_zh: str = Field(default="", description="中文品名")
    name_en: str = Field(default="", description="英文品名")
    shape: str = Field(default="", description="形狀")
    color: str = Field(default="", description="顏色")
    special_dosage_form: str = Field(default="", description="特殊劑型")
    odor: str = Field(default="", description="特殊氣味")
    score_line: str = Field(default="", description="刻痕")
    dimensions: str = Field(default="", description="外觀尺寸")
    imprint_1: str = Field(default="", description="標註一")
    imprint_2: str = Field(default="", description="標註二")
    image_url: str = Field(default="", description="外觀圖檔連結 (官方 hosted URL)")


class InsertImage(BaseModel):
    """One `<VALUE type="image" encode="1">` payload attached to a section.

    TFDA embeds base64-encoded images (e.g. 藥品外觀) inline in the insert XML.
    The base64 string is retained verbatim; `size_bytes` is the decoded length.
    """

    mime: str = Field(default="", description="MIME type from the `mimetype` attribute.")
    size_bytes: int = Field(default=0, description="Decoded payload size in bytes.")
    data: str = Field(default="", description="Base64-encoded image payload (encode=1).")


class InsertSection(BaseModel):
    """One section of a 仿單."""

    number: str = Field(description="Section number like '3' or '3.1'")
    level: int = Field(description="1 = top-level section, 2 = subsection")
    title: str = Field(description="Section title")
    text: str = Field(
        default="", description="HTML-decoded body text (may contain inline HTML tags)"
    )
    images: list[InsertImage] = Field(
        default_factory=list, description="Inline base64 images on this section (usually empty)."
    )
    children: list["InsertSection"] = Field(default_factory=list)


class DrugInsert(BaseModel):
    """Parsed GetDrugDoc XML — one DOCUMENT entry."""

    license_no: str
    name_zh: str
    name_en: str
    drug_type: str = Field(default="")
    version: str = Field(default="")
    update_date: str = Field(default="")
    characteristics_html: str = Field(default="")
    characteristics_present: bool = Field(default=False)
    characteristics_has_children: bool = Field(default=False)
    warning_html: str = Field(default="")
    warning_present: bool = Field(default=False)
    warning_has_children: bool = Field(default=False)
    sections: list[InsertSection] = Field(default_factory=list)
    main_factory: list[dict[str, str]] = Field(default_factory=list)
    sub_factories: list[dict[str, str]] = Field(default_factory=list)
    companies: list[dict[str, str]] = Field(default_factory=list)


class Citation(BaseModel):
    """Citation envelope attached to every response."""

    source_name: str = "衛生福利部食品藥物管理署"
    source_type: str = Field(description="'仿單' | '許可證資料'")
    license_no: str | None = None
    section: str | None = None
    source_url: str
    retrieved_at: datetime
    last_update_date: str | None = None
    source_text: str = Field(description="Verbatim passage from the source")


InsertSection.model_rebuild()


class NhiDrugItem(BaseModel):
    """One currently-effective NHI drug item (健保用藥品項), internal shape.

    Sourced from 健保署 open data A21030000I-E41001-001. Only rows whose
    有效迄日 is the 9991231 sentinel are represented — exactly one per
    藥品代號 (measured: 45,175 codes, 45,175 current rows).
    """

    nhi_code: str
    name_zh: str
    name_en: str
    ingredient: str
    form: str
    spec_amount: str
    spec_unit: str
    single_or_compound: str
    drug_classify: str
    atc_code: str
    reimbursement_status: Literal["reimbursed", "delisted", "not_priced"]
    price: float | None
    price_raw: str
    effective_start: str | None
    effective_end: str | None
    vendor: str
    manufacturer: str
    payment_rule_sections: list[str]
    payment_rule_urls: list[str]
    license_no: str | None


class NhiCacheMeta(BaseModel):
    """Sidecar recorded next to the NHI item cache.

    `payload_sha256` is the version identity. The two upstream timestamps are
    stored only to decide whether a download is worth attempting: neither is
    trusted, because the same metadata response has been observed carrying a
    `modified` 13 days later than its own `resourceModified`.
    """

    payload_sha256: str
    content_length: int
    row_count: int
    modified: str
    resource_modified: str
    downloaded_at: str


class NhiMetadata(BaseModel):
    """The three fields read from the 2 KB NHI dataset-metadata probe."""

    modified: str
    resource_modified: str
    number_of_data: int
