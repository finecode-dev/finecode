"""Victim module: one killed, one survived, one untested function."""

import logging

logger = logging.getLogger(__name__)


def add(a, b):
    return a + b


def process(items):
    logger.info("processing %d items", len(items))
    return [x * 2 for x in items]


def helper_unused(x):
    return x * 2
