# Alternatives to Acousmaton

## [TubeCast](https://gitlab.com/alcibiade/tubecast)

TubeCast is a self-hosted Python server that turns YouTube channels into podcast RSS feeds. It checks for new videos, downloads them in the background and converts them to MP3 so episodes are ready before you press play.

[Acousmaton](README.md#how-playback-works) converts audio when a player requests an episode and caches it temporarily. This saves bandwidth and disk space for episodes nobody requests, though the first listener may wait for conversion to start.
