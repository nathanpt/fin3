# Storage

Pluggable storage layer (`StorageBackend`) with local Parquet (`ParquetStorage`)
and pure-pandas in-memory (`MemoryStorage`) backends out of the box, plus
optional ArcticDB (`ArcticStorage`, via `fin3[arcticdb]`) for MinIO/S3 and LMDB
deployments. Includes cross-process locking and defragmentation utilities.

## StorageBackend & Factory

::: fin3.storage.base.StorageBackend
::: fin3.storage.base.create_storage

## ParquetStorage

::: fin3.storage.parquet.ParquetStorage

## MemoryStorage

::: fin3.storage.memory.MemoryStorage

## ArcticStorage (optional `fin3[arcticdb]`)

::: fin3.storage.arctic.ArcticStorage

## Locking

::: fin3.storage.locking.SymbolLock
::: fin3.storage.locking.LockAcquisitionError

## Defragmentation

::: fin3.storage.defrag.SymbolDefragResult
::: fin3.storage.defrag.DefragReport
::: fin3.storage.defrag.get_fragmentation_info
::: fin3.storage.defrag.defragment_library
