"""Admin entrypoint: find, and optionally clear, the primary key hashes that
entries merged into another still carry.

A merge clears the merged-away entry's hash, and every path that rewrites it
now goes through wip_auth.composite_key.entry_key_hash, which keeps it clear.
Data written before that may still hold a hash a rewrite stamped back. Such an
entry claims nothing (the claim derivers key on merged_into), so this is
hygiene, not a repair the claim gate needs. Read-only unless --repair:

    # inside the registry container (has MONGO_URI to its own mongo):
    python -m registry.admin_merged_away_hashes            # count
    python -m registry.admin_merged_away_hashes --repair   # count and clear

Idempotent: a re-run finds nothing left to clear.
"""

import argparse
import asyncio
import logging
import os

from beanie import init_beanie
from motor.motor_asyncio import AsyncIOMotorClient

from wip_auth.mongo import mongo_client_options, mongo_identity

from .models.composite_key_claim import CompositeKeyClaim
from .models.entry import RegistryEntry
from .services.claims import merged_away_hashes


async def _main(repair: bool) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    mongo_uri = os.getenv("MONGO_URI", "mongodb://localhost:27017/")
    db_name = os.getenv("DATABASE_NAME", "wip_registry")
    print(f"Connecting to MongoDB at {mongo_uri} as {mongo_identity()} (db={db_name})...")
    client: AsyncIOMotorClient = AsyncIOMotorClient(mongo_uri, **mongo_client_options())
    await init_beanie(database=client[db_name], document_models=[RegistryEntry, CompositeKeyClaim])
    summary = await merged_away_hashes(repair=repair)
    print(f"Merged-away entries carrying a hash: {summary}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repair", action="store_true", help="clear the hashes found")
    asyncio.run(_main(parser.parse_args().repair))
