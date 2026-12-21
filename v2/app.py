"""Entry point. Run from the repo root: python -m v2.app"""

import logging

from .telegram_utils import load_settings, run_polling


def main() -> None:
    logging.basicConfig(
        format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
    )
    # httpx logs every getUpdates request at INFO, which drowns out the messages.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    run_polling(load_settings())


if __name__ == "__main__":
    main()
