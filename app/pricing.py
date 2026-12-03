from app.config import FIRST_PAGE_CENTS, EXTRA_PAGE_CENTS


def order_price_cents(pages: int) -> int:
    if pages <= 0:
        return 0
    return FIRST_PAGE_CENTS + EXTRA_PAGE_CENTS * (pages - 1)


def dollars(cents: int) -> str:
    return f"${cents/100:,.2f}"
