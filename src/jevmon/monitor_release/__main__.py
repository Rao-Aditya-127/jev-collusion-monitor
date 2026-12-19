"""Command-line entry for the offline monitor demonstration."""

import argparse
import asyncio
import json

from .demo import SCENARIOS, run_chronological_demo, run_demo


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--scenario", choices=SCENARIOS, help="Run one fictional scenario.")
    mode.add_argument("--chronological", action="store_true", help="Demonstrate context refresh and investigation memory.")
    options = parser.parse_args()

    async def demo():
        if options.chronological:
            return await run_chronological_demo()
        scenarios = (options.scenario,) if options.scenario else SCENARIOS
        return [await run_demo(scenario) for scenario in scenarios]

    print(json.dumps(asyncio.run(demo()), indent=2))


if __name__ == "__main__":
    main()
