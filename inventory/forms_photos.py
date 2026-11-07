from django import forms
from django.conf import settings

from inventory.services.photos import CAPTION_MAX


class PhotoUploadForm(forms.Form):
    # FileField, not ImageField: Pillow validation lives in the photo service.
    image = forms.FileField(required=True)
    caption = forms.CharField(max_length=CAPTION_MAX, required=False)

    def clean_image(self):
        image = self.cleaned_data["image"]
        if image.size > settings.HOARDWARE_PHOTO_MAX_BYTES:
            raise forms.ValidationError("That file is too large.")
        return image


class CaptionForm(forms.Form):
    caption = forms.CharField(max_length=CAPTION_MAX, required=False)
