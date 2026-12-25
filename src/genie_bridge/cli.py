"""CLI entry point for genie-gateway."""
from __future__ import annotations

import argparse
import asyncio

from genie_bridge.config import load_config
from genie_bridge.gateway import GenieGateway


def run_gateway():
    parser = argparse.ArgumentParser(description="Tmall Genie local AliGenie gateway & XiaoZhi bridge")
    parser.add_argument("-c", "--config", default=None, help="Path to YAML config file (default: config.yaml)")
    args = parser.parse_args()
    cfg = load_config(args.config)
    gw = GenieGateway(cfg)
    asyncio.run(gw.serve())


if __name__ == "__main__":
    run_gateway()
