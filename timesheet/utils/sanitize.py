import nh3

# What the Quill editor and format_erp_description can produce.
ALLOWED_TAGS = {
    'a', 'b', 'blockquote', 'br', 'code', 'del', 'div', 'em', 'h1', 'h2', 'h3',
    'h4', 'h5', 'h6', 'i', 'li', 'ol', 'p', 'pre', 's', 'span', 'strike',
    'strong', 'sub', 'sup', 'u', 'ul',
}
ALLOWED_ATTRIBUTES = {
    '*': {'class'},
    'a': {'href', 'target'},
}
ALLOWED_URL_SCHEMES = {'http', 'https', 'mailto'}


def _filter_attribute(tag, attribute, value):
    """Keep only Quill's own formatting classes, e.g. "ql-indent-1"."""
    if attribute != 'class':
        return value
    return ' '.join(
        name for name in value.split() if name.startswith('ql-')) or None


def sanitize_html(html):
    """Strip everything but basic formatting from user supplied HTML."""
    if not html:
        return html
    return nh3.clean(
        html,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRIBUTES,
        attribute_filter=_filter_attribute,
        url_schemes=ALLOWED_URL_SCHEMES,
    )
