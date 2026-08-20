"""Pipeline stages.

Each module here is one step of the transformation from "an item a source
published" to "a scored story": normalization, deduplication, clustering,
topic classification and the trend engine. They are plain functions and small
services over the repositories, not a framework.
"""
