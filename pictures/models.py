import abc
import dataclasses
import io
import math
from fractions import Fraction
from pathlib import Path
from types import NotImplementedType

from django.contrib.admin.widgets import AdminFileWidget
from django.core import checks
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.db.models import ImageField
from django.db.models.fields.files import ImageFieldFile
from django.urls import reverse
from django.utils.module_loading import import_string
from PIL import Image, ImageCms, ImageOps

from pictures import conf, utils
from pictures.widgets import AdminPictureWidget

__all__ = ["Picture", "PictureField", "PictureFieldFile"]


@dataclasses.dataclass
class Picture(abc.ABC):
    """
    An abstract picture class similar to Django's image class.

    Subclasses will need to implement the `url` property.
    """

    parent_name: str
    file_type: str
    aspect_ratio: str | Fraction | None
    storage: Storage
    width: int

    def __post_init__(self):
        self.aspect_ratio = Fraction(self.aspect_ratio) if self.aspect_ratio else None

    def __hash__(self):
        return hash(self.url)

    def __eq__(self, other):
        if not isinstance(other, type(self)):
            return NotImplemented
        return self.deconstruct() == other.deconstruct()

    def deconstruct(self):
        return (
            f"{self.__class__.__module__}.{self.__class__.__qualname__}",
            (
                self.parent_name,
                self.file_type,
                str(self.aspect_ratio) if self.aspect_ratio else None,
                self.storage.deconstruct(),
                self.width,
            ),
            {},
        )

    @property
    @abc.abstractmethod
    def url(self) -> str:
        """Return the URL of the picture."""


class PillowPicture(Picture):
    """Use the Pillow library to process images."""

    @property
    def url(self) -> str:
        if conf.app_settings.USE_PLACEHOLDERS:
            return reverse(
                "pictures:placeholder",
                kwargs={
                    "alt": Path(self.parent_name).stem,
                    "width": self.width,
                    "ratio": (
                        f"{self.aspect_ratio.numerator}x{self.aspect_ratio.denominator}"
                        if self.aspect_ratio
                        else "3x2"
                    ),
                    "file_type": self.file_type,
                },
            )
        return self.storage.url(self.name)

    @property
    def height(self) -> int | None:
        if self.aspect_ratio:
            return math.floor(self.width / self.aspect_ratio)
        return None

    @property
    def name(self) -> str:
        path = Path(self.parent_name).with_suffix("")
        if self.aspect_ratio:
            path /= str(self.aspect_ratio).replace("/", "_")
        return str(path / f"{self.width}w.{self.file_type.lower()}")

    @property
    def path(self) -> Path:
        return Path(self.storage.path(self.name))

    @staticmethod
    def pre_process(image: Image.Image) -> Image.Image:
        image = ImageOps.exif_transpose(image)
        try:
            icc_profile = image.info["icc_profile"]
        except KeyError:
            image = image.convert(mode="RGBA")
        else:
            with io.BytesIO() as buffer:
                buffer.write(icc_profile)
                buffer.seek(0)
                source_profile = ImageCms.ImageCmsProfile(buffer)
            srgb_profile = ImageCms.createProfile("sRGB")
            image = ImageCms.profileToProfile(
                image,
                source_profile,
                srgb_profile,
                outputMode="RGBA",
            )
        return image

    def resize(self, image: Image.Image) -> Image.Image:
        image = image.copy()  # avoid modifying the original image
        if self.file_type == "JPEG":
            image = image.convert("RGB")

        height = self.height or self.width / Fraction(*image.size)
        size = math.floor(self.width), math.floor(height)

        if self.aspect_ratio:
            image = ImageOps.fit(image, size)
        else:
            image.thumbnail(size)
        return image

    def save(self, image):
        with io.BytesIO() as file_buffer:
            img = self.resize(image)
            img.save(file_buffer, format=self.file_type, exif=b"", icc_profile=b"")
            self.storage.delete(self.name)  # avoid any filename collisions
            self.storage.save(self.name, ContentFile(file_buffer.getvalue()))

    def delete(self):
        self.storage.delete(self.name)


class PictureFieldFile(ImageFieldFile):
    def __xor__(self, other) -> tuple[set[Picture], set[Picture]] | NotImplementedType:
        """Return the new and obsolete :class:`Picture` instances."""
        if not isinstance(other, PictureFieldFile):
            return NotImplemented
        new = self.get_picture_files_list() - other.get_picture_files_list()
        obsolete = other.get_picture_files_list() - self.get_picture_files_list()

        return new, obsolete

    def save(self, name, content, save=True):
        super().save(name, content, save)
        self.save_all()

    def save_all(self):
        self.update_all()

    def delete(self, save=True):
        self.delete_all()
        super().delete(save=save)

    def delete_all(self):
        if self:
            import_string(conf.app_settings.PROCESSOR)(
                storage=self.storage.deconstruct(),
                file_name=self.name,
                sender=self.sender,
                new=[],
                old=[i.deconstruct() for i in self.get_picture_files_list()],
            )

    def update_all(self, other: PictureFieldFile | None = None):
        if self:
            if not other:
                new = self.get_picture_files_list()
                old = []
            else:
                new, old = self ^ other
            import_string(conf.app_settings.PROCESSOR)(
                storage=self.storage.deconstruct(),
                file_name=self.name,
                sender=self.sender,
                new=[i.deconstruct() for i in new],
                old=[i.deconstruct() for i in old],
            )

    @property
    def sender(self) -> tuple[str, str, str]:
        """Return the JSON-serializable (app label, model name, field name) triple."""
        return (
            self.field.model._meta.app_label,
            self.field.model._meta.model_name,
            self.field.name,
        )

    def _get_image_dimensions(self):
        if not hasattr(self, "_dimensions_cache"):
            if close := self.closed:
                self.open()
            file_pos = self.tell()
            try:
                self.seek(0)
                img = Image.open(self)
                self._dimensions_cache = img.size
                if img.getexif().get(0x0112, 1) in (5, 6, 7, 8):
                    # EXIF tag 0x0112 (Orientation); values 5-8 indicate the stored
                    # image is rotated 90 or 270 degrees, so width and height swap.
                    self._dimensions_cache = self._dimensions_cache[::-1]
            finally:
                if close:
                    self.close()
                else:
                    self.seek(file_pos)
        return self._dimensions_cache

    @property
    def width(self):
        self._require_file()
        if self._committed and self.field.width_field:  # NoQA SIM102
            if width := getattr(self.instance, self.field.width_field, None):
                # get width from width field, to avoid loading image
                return width
        return self._get_image_dimensions()[0]

    @property
    def height(self):
        self._require_file()
        if self._committed and self.field.height_field:  # NoQA SIM102
            if height := getattr(self.instance, self.field.height_field, None):
                # get height from height field, to avoid loading image
                return height
        return self._get_image_dimensions()[1]

    @property
    def aspect_ratios(self) -> dict[Fraction | None, dict[str, dict[int, Picture]]]:
        self._require_file()
        return self.get_picture_files(
            file_name=self.name,
            img_width=self.width,
            img_height=self.height,
            storage=self.storage,
            field=self.field,
        )

    @staticmethod
    def get_picture_files(
        *,
        file_name: str,
        img_width: int,
        img_height: int,
        storage: Storage,
        field: PictureField,
    ) -> dict[Fraction | None, dict[str, dict[int, Picture]]]:
        picture_class = import_string(conf.app_settings.PICTURE_CLASS)
        return {
            ratio: {
                file_type: {
                    width: picture_class(file_name, file_type, ratio, storage, width)
                    for width in utils.source_set(
                        (img_width, img_height),
                        ratio=ratio,
                        max_width=field.container_width,
                        cols=field.grid_columns,
                    )
                }
                for file_type in field.file_types
            }
            for ratio in field.aspect_ratios
        }

    def get_picture_files_list(self) -> set[Picture]:
        return {
            picture
            for sources in self.aspect_ratios.values()
            for srcset in sources.values()
            for picture in srcset.values()
        }


class PictureField(ImageField):
    attr_class = PictureFieldFile

    def __init__(
        self,
        verbose_name=None,
        name=None,
        aspect_ratios: list[str | Fraction | None] = None,
        container_width: int = None,
        file_types: list[str] = None,
        pixel_densities: list[int] = None,
        grid_columns: int = None,
        breakpoints: {str: int} = None,
        **kwargs,
    ):
        settings = conf.app_settings
        self.aspect_ratios = aspect_ratios or [None]
        self.container_width = container_width or settings.CONTAINER_WIDTH
        self.file_types = file_types or settings.FILE_TYPES
        self.pixel_densities = pixel_densities or settings.PIXEL_DENSITIES
        self.grid_columns = grid_columns or settings.GRID_COLUMNS
        self.breakpoints = breakpoints or settings.BREAKPOINTS
        super().__init__(
            verbose_name=verbose_name,
            name=name,
            **kwargs,
        )

    def formfield(self, **kwargs):
        if kwargs.get("widget") is AdminFileWidget:
            kwargs["widget"] = AdminPictureWidget
        return super().formfield(**kwargs)

    def check(self, **kwargs):
        return (
            super().check(**kwargs)
            + self._check_aspect_ratios()
            + self._check_width_height_field()
        )

    def _check_aspect_ratios(self):
        errors = []
        if self.aspect_ratios:
            for ratio in self.aspect_ratios:
                if ratio is not None:
                    try:
                        Fraction(ratio)
                    except ValueError:
                        errors.append(
                            checks.Error(
                                "Invalid aspect ratio",
                                obj=self,
                                id="fields.E100",
                                hint="Aspect ratio must be a fraction, e.g. '16/9'",
                            )
                        )
        return errors

    def _check_width_height_field(self):
        if not (self.width_field and self.height_field):
            return [
                checks.Warning(
                    "width_field and height_field attributes are missing",
                    obj=self,
                    id="fields.E101",
                    hint=f"Please add two positive integer fields to '{self.model._meta.app_label}.{self.model.__name__}' and add their field names as the 'width_field' and 'height_field' attribute for your picture field. Otherwise Django will not be able to cache the image aspect size causing disk IO and potential response time increases.",
                )
            ]
        return []

    def deconstruct(self):
        name, path, args, kwargs = super().deconstruct()
        return (
            name,
            path,
            args,
            {
                **kwargs,
                "aspect_ratios": self.aspect_ratios,
                "container_width": self.container_width,
                "file_types": self.file_types,
                "pixel_densities": self.pixel_densities,
                "grid_columns": self.grid_columns,
                "breakpoints": self.breakpoints,
            },
        )
