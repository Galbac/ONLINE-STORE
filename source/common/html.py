import nh3


def sanitize_legal_html(value: str) -> str:
    return nh3.clean(
        value,
        attributes={
            **nh3.ALLOWED_ATTRIBUTES,
            "*": {"style", "title"},
            "a": {*nh3.ALLOWED_ATTRIBUTES["a"], "target"},
        },
        url_schemes={"http", "https", "mailto", "tel"},
        filter_style_properties={
            "text-align", "font-weight", "font-style", "text-decoration",
            "font-size", "font-family", "line-height", "color", "background-color",
            "margin-left", "padding-left",
        },
    )
