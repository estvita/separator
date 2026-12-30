"""Create, edit and delete one language version of a WhatsApp template in Meta and in our database."""

import copy
import re

from django import forms
from django.utils.translation import get_language
from django.utils.translation import gettext_lazy as _

from . import utils
from .models import MEDIA_FORMATS

EDITABLE_STATUSES = {"APPROVED", "REJECTED", "PAUSED"}
CATEGORIES = (("UTILITY", _("Utility")), ("MARKETING", _("Marketing")), ("AUTHENTICATION", _("Authentication")))
# developers.facebook.com/documentation/business-messaging/whatsapp/templates/supported-languages; the page names them.
LANGUAGES = (
    "af sq ar ar_EG ar_AE ar_LB ar_MA ar_QA az be_BY bn bn_IN bg ca zh_CN zh_HK zh_TW hr cs da prs_AF nl nl_BE en en_GB "
    "en_US en_AE en_AU en_CA en_GH en_IE en_IN en_JM en_MY en_NZ en_QA en_SG en_UG en_ZA et fil fi fr fr_BE fr_CA fr_CH "
    "fr_CI fr_MA ka de de_AT de_CH el gu ha he hi hu id ga it ja kn kk rw_RW ko ky_KG lo lv lt mk ms ml mr nb ps_AF fa pl "
    "pt_BR pt_PT pa ro ru sr si_LK sk sl es es_AR es_CL es_CO es_CR es_DO es_EC es_HN es_MX es_PA es_PE es_ES es_UY sw sv "
    "ta te th tr uk ur uz vi zu"
).split()
# What the Resumable Upload API takes: {MIME type: (file name, formats of a header, MB, first bytes, their offset)}.
# The size is the limit of the message with this file ("Supported media types"); of a document ours, Meta takes 100 MB.
SAMPLES = {
    "image/jpeg": ("sample.jpg", {"IMAGE"}, 5, b"\xff\xd8\xff", 0),
    "image/png": ("sample.png", {"IMAGE"}, 5, b"\x89PNG", 0),
    "video/mp4": ("sample.mp4", {"VIDEO", "GIF"}, 16, b"ftyp", 4),
    "application/pdf": ("sample.pdf", {"DOCUMENT"}, 25, b"%PDF", 0),
}
UNCONFIRMED = _("Meta did not confirm the request. Check the template in WhatsApp Manager before sending it again.")


class MetaTemplateError(Exception):
    """The change is not confirmed by Meta; details: Meta's error."""

    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details or {}


class SampleError(MetaTemplateError):
    """The sample file of a media header is missing or unusable; nothing was sent for review."""


class TemplateForm(forms.Form):
    name = forms.RegexField(regex=r"^[a-z0-9_]+\Z", max_length=255, label=_("Name"),
                            help_text=_("Only lowercase Latin letters, digits and underscores."))
    language = forms.ChoiceField(choices=[(code, code) for code in LANGUAGES], label=_("Language"))
    category = forms.ChoiceField(choices=CATEGORIES, label=_("Category"))
    # Meta's components: the page fills them in from its fields (static/js/waba-template-editor.js).
    components = forms.JSONField(initial=list, widget=forms.HiddenInput)
    header_file = forms.FileField(required=False, label=_("Sample file"))

    def __init__(self, *args, template=None, **kwargs):
        self.template = template
        super().__init__(*args, **kwargs)
        self.fields["language"].initial = (get_language() or "en")[:2]
        if template:
            self.fields["language"].choices = [(template.lang, template.lang)]
            self.initial.update(name=template.name, language=template.lang, category=template.category,
                                components=template.components)
            self.fields["name"].disabled = self.fields["language"].disabled = True
            self.fields["category"].disabled = template.status == "APPROVED"
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-control"

    def clean_components(self):
        components = self.cleaned_data["components"]
        try:
            valid = all(isinstance(part["type"], str) for part in _parts(components))
        except (AttributeError, KeyError, TypeError):
            valid = False
        if not valid:
            raise forms.ValidationError(_("Provide a list of template components with a type for each component."))
        types = _variable_types(components)
        if len(types) > 1:
            raise forms.ValidationError(
                _("All variables of a template must be of one type: numbers like {{1}} or names like {{first_name}}.")
            )
        # An edit has no parameter_format: Meta keeps the one the template was created with.
        if self.template and types and _variable_types(self.template.components or []) - types:
            raise forms.ValidationError(_("The type of variables of an existing template cannot be changed."))
        return components

    def clean(self):
        data = super().clean()
        if self.template and self.template.status not in EDITABLE_STATUSES:
            raise forms.ValidationError(_("Only approved, rejected or paused templates can be edited."))
        return data


def _parts(components):
    """The components of a template with those of its carousel cards."""
    for component in components:
        yield component
        for card in component.get("cards") or []:
            yield from card["components"]


def _variable_types(components):
    """The values of Meta's parameter_format the texts need; a template has only one."""
    names = [name for part in _parts(components) for name in re.findall(r"\{\{(\w+)\}\}", str(part.get("text") or ""))]
    return {"POSITIONAL" if name.isdigit() else "NAMED" for name in names}


def _format(part):
    return str(part.get("format") or "").upper()


def _media_headers(components):
    return [part for part in _parts(components) if part["type"].upper() == "HEADER" and _format(part) in MEDIA_FORMATS]


def _handle(header):
    """The sample of a media header: an upload handle, or a link to the file (so Meta returns it)."""
    example = header.get("example")
    handles = example.get("header_handle") if isinstance(example, dict) else None
    if isinstance(handles, list):
        handles = handles[0] if handles else None
    return handles if isinstance(handles, str) else ""


def _meta(function, **kwargs):
    try:
        return function(**kwargs)
    except Exception as exc:
        details = utils.extract_error_data(exc.args[0]) if exc.args else {}
        raise MetaTemplateError(details.get("error_user_msg") or details.get("message") or UNCONFIRMED, details) from exc


def _change(waba, endpoint, method, payload, confirmed):
    reply = _meta(utils.call_api, waba=waba, endpoint=endpoint, method=method, payload=payload)
    if not reply.get(confirmed):
        raise MetaTemplateError(UNCONFIRMED)
    return reply


def _check_app(waba):
    if not waba.app_id:
        raise MetaTemplateError(_("No Meta app is connected to this account."))


def _download(url):
    try:
        with utils.request_media_url(url, public_only=True) as response:
            response.raise_for_status()
            return utils.read_limited_media(response.iter_content(chunk_size=256 * 1024))
    except (ValueError, OSError) as exc:  # OSError: every error of requests and of the name lookup
        raise SampleError(_("The sample file cannot be loaded: %(error)s") % {"error": str(exc)[:300]}) from exc


def _too_large(size):
    return SampleError(_("The sample file is larger than %(size)s MB.") % {"size": size})


def _upload(waba, header, content):
    """Put the file into the header as Meta takes it. Its type comes from the content: a browser or a site may name
    another one."""
    for mime_type, (file_name, formats, size, magic, offset) in SAMPLES.items():
        if _format(header) in formats and content[offset:offset + len(magic)] == magic:
            if len(content) > size * 1024 * 1024:
                raise _too_large(size)
            handle = _meta(utils.upload_file_handle, waba=waba, content=content, mime_type=mime_type, file_name=file_name)
            header["example"] = {"header_handle": [handle]}
            return
    types = " / ".join(
        mime_type.split("/")[1].upper() for mime_type, sample in SAMPLES.items() if _format(header) in sample[1]
    )
    raise SampleError(_("The sample file does not match the header type: %(types)s is needed.") % {"types": types})


def _with_samples(waba, components, template, file):
    """The components with an upload handle in every media header. file: the sample of the first one. A sample left as
    it was in an edited template is uploaded again: a header takes only a handle, and Meta returns a temporary link."""
    components = copy.deepcopy(components)
    headers = _media_headers(components)
    if file and headers:
        try:
            content = utils.read_limited_media(file.chunks())
        except utils.MediaTooLargeError as exc:
            raise _too_large(25) from exc
        _upload(waba, headers[0], content)
    saved = {_handle(header) for header in _media_headers(template.components)} if template else set()
    current = None
    for index, header in enumerate(headers):
        if file and index == 0:
            continue
        handle = _handle(header)
        if template and (not handle or handle in saved):
            if current is None:
                current = _media_headers(_meta(
                    utils.call_api, waba=waba, endpoint=template.id, payload={"fields": "components"},
                ).get("components") or [])
            same = index < len(current) and _format(current[index]) == _format(header)
            handle = _handle(current[index]) if same else ""
        if not handle:
            raise SampleError(_("Add a sample file for the media header."))
        if "://" in handle:
            _upload(waba, header, _download(handle))
    return components


def refresh_template(template):
    """The template as Meta has it now: an edit replaces all of it."""
    _check_app(template.waba)
    return _meta(utils.fetch_template, waba=template.waba, template_id=template.id)


def submit_template(waba, form):
    """Send a valid form to Meta for review and save the template with the status Meta gives."""
    _check_app(waba)
    data, template = form.cleaned_data, form.template
    components = _with_samples(waba, data["components"], template, data["header_file"])
    fields = {**{key: data[key] for key in ("name", "language", "category")}, "components": components}
    if template is None:
        named = "NAMED" in _variable_types(components)
        reply = _change(waba, f"{waba.waba_id}/message_templates", "post",
                        {**fields, **({"parameter_format": "NAMED"} if named else {})}, "id")
        return utils.save_template(waba, {**fields, "status": "PENDING", **reply})

    payload = {"components": components}
    if data["category"] != template.category:
        payload["category"] = data["category"]
    _change(waba, template.id, "post", payload, "success")
    try:
        # The answer to an edit has no status.
        return utils.fetch_template(waba, template.id)
    except Exception:
        # The edit is accepted; a webhook or a sync brings the status later.
        return utils.save_template(waba, {**fields, "id": template.id, "status": "PENDING"})


def delete_template(template):
    """hsm_id with the name: the name alone deletes the template in every language."""
    waba = template.waba
    _check_app(waba)
    reply = _change(waba, f"{waba.waba_id}/message_templates", "delete",
                    {"hsm_id": template.id, "name": template.name}, "success")
    template.delete()
    return reply
