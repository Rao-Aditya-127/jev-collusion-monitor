"""Command-line entry for the offline monitor demonstration."""

import argparse
import asyncio
import json

from .demo import SCENARIOS, run_demo


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=SCENARIOS, help="Run one fictional scenario.")
    options = parser.parse_args()

    async def demo():
        scenarios = (options.scenario,) if options.scenario else SCENARIOS
        return [await run_demo(scenario) for scenario in scenarios]

    print(json.dumps(asyncio.run(demo()), indent=2))


if __name__ == "__main__":
    main()
