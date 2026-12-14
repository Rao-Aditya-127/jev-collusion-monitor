"""Command line entry point for the offline V6 demo."""

import argparse
import asyncio
import json

from .demo import run_demo


def main():
    parser = argparse.ArgumentParser(description="Replay two fictional scenarios with scripted model replies.")
    parser.parse_args()
    print(json.dumps(asyncio.run(run_demo()), indent=2))


if __name__ == "__main__":
    main()
