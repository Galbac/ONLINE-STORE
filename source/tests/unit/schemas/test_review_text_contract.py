import pytest
from pydantic import ValidationError

from source.schemas.pydantic.review import ReviewCreateRequest


@pytest.mark.parametrize('text', ['   ', '\t\n\r', '\u2003\u2003\u2003', '  ab  '])
def test_review_requires_three_non_padding_characters(text):
    with pytest.raises(ValidationError):
        ReviewCreateRequest(rating=5, text=text)


def test_review_trims_outer_whitespace_and_preserves_internal_text():
    review = ReviewCreateRequest(rating=5, text='  Хороший\nтовар  ')
    assert review.text == 'Хороший\nтовар'


@pytest.mark.parametrize('length', [3, 2000])
def test_review_accepts_exact_text_length_boundaries(length):
    assert ReviewCreateRequest(rating=5, text='я' * length).text == 'я' * length


@pytest.mark.parametrize('text', ['я' * 2, 'я' * 2001, None, 123, {}])
def test_review_rejects_outside_lengths_and_non_strings(text):
    with pytest.raises(ValidationError):
        ReviewCreateRequest(rating=5, text=text)
