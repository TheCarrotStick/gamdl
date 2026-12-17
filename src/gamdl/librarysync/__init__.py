"""Apple Music library-sync tooling folded into the gamdl package.

This package ports the standalone asyncio scripts that lived in
``library-cleanup/cloudtools/`` (work-artifacts scratch folder, git-ignored)
into a proper, testable package.  Every tool keeps its original CLI behavior,
flag names and default artifact/log paths; heavy imports (``gamdl.api``) are
lazy so the pure logic can be unit-tested without the native vendor stack.

Modules and the cloudtools scripts they replace:

===========================  ==========================================
``gamdl.librarysync.cloud_add``      cloud_add.py
``gamdl.librarysync.cloud_delete``   cloud_delete.py
``gamdl.librarysync.karaoke``        karaoke-sync.py
``gamdl.librarysync.export``         playlist_export.py
``gamdl.librarysync.inventory``      cloud_songs_rich.py, album_tracks.py,
                                     check_gone.py (subcommands)
``gamdl.librarysync.catalog_search`` apm-search.py, apm-lyrics.py
                                     (subcommands)
``gamdl.librarysync.lyrics_audit``   none-lyrics-check.py
``gamdl.librarysync.hygiene``        scope-audit.py, lyric-audit.py,
                                     sidecar-remove.py, timing-truth.py
                                     (subcommands)
===========================  ==========================================

Invocation: ``python -m gamdl.librarysync.<module> [args...]``.

The cloudtools scripts can be replaced by thin shims that delegate to the
package, e.g. ``cloud_add.py``::

    #!/usr/bin/env python3
    # Thin shim: real implementation in gamdl.librarysync.cloud_add
    import sys

    from gamdl.librarysync.cloud_add import main

    if __name__ == "__main__":
        sys.exit(main(sys.argv[1:]))
"""