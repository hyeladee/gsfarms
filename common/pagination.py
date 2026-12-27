"""
One shape for a page of a list (architecture doc §1.3.2): 50 rows by default,
200 at most, with the total count, in a stable order the caller chooses.
"""

from dataclasses import dataclass
from typing import Generic, TypeVar

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200

T = TypeVar("T")


@dataclass(frozen=True)
class Page(Generic[T]):
    items: tuple[T, ...]
    total: int  # rows in the whole list, not only on this page
    page: int  # 1-based, already corrected to fit the list
    page_size: int

    @property
    def pages(self) -> int:
        return max(1, -(-self.total // self.page_size))

    @property
    def has_previous(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        return self.page < self.pages

    @property
    def previous_page(self) -> int:
        return self.page - 1

    @property
    def next_page(self) -> int:
        return self.page + 1


def clean_page_size(page_size: int) -> int:
    """Between 1 and MAX_PAGE_SIZE; anything else falls back to the limits."""
    return min(max(int(page_size), 1), MAX_PAGE_SIZE)


def make_page(queryset, page: int, page_size: int, build) -> Page:
    """
    Cut one page out of an ordered queryset. `build` turns a row into the shape
    returned to the caller. A page number below 1 is page 1, and one past the
    end is the last page, so a stale link never shows an error.
    """
    size = clean_page_size(page_size)
    total = queryset.count()
    last = max(1, -(-total // size))
    number = min(max(int(page), 1), last)
    start = (number - 1) * size
    rows = tuple(build(row) for row in queryset[start : start + size])
    return Page(items=rows, total=total, page=number, page_size=size)
