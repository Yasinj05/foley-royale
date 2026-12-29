from __future__ import annotations

import httpx
import pytest

from app.recognizer import (
    CoverCandidate,
    extract_cover_candidates,
    extract_itunes_candidates,
    search_itunes_covers,
)


def test_shazam_candidates_prioritize_album_art_and_extract_album_metadata() -> None:
    track = {
        "images": {
            "background": "https://art.example/artist-background.jpg",
            "coverart": "https://art.example/cover-100x100bb.jpg",
            "coverarthq": "https://art.example/cover-600x600bb.jpg",
        },
        "share": {"image": "https://art.example/share-image.jpg"},
        "sections": [
            {
                "type": "ALBUM",
                "image": "https://art.example/section-album.jpg",
                "metadata": [{"title": "Album", "text": "Yeezus"}],
            }
        ],
    }

    candidates, album = extract_cover_candidates(track)

    assert candidates == [
        CoverCandidate("https://art.example/cover-600x600bb.jpg", "shazam"),
        CoverCandidate("https://art.example/cover-100x100bb.jpg", "shazam"),
        CoverCandidate("https://art.example/share-image.jpg", "shazam"),
        CoverCandidate("https://art.example/section-album.jpg", "shazam"),
        CoverCandidate("https://art.example/artist-background.jpg", "shazam"),
    ]
    assert album == "Yeezus"


def test_itunes_candidates_match_artist_title_and_prioritize_album() -> None:
    payload = {
        "results": [
            {
                "artistName": "Rihanna",
                "trackName": "FourFiveSeconds",
                "collectionName": "FourFiveSeconds - Single",
                "artworkUrl100": "https://art.example/unrelated/100x100bb.jpg",
            },
            {
                "artistName": "Kanye West",
                "trackName": "Bad News",
                "collectionName": "Other Album",
                "artworkUrl100": "https://art.example/other/100x100bb.jpg",
            },
            {
                "artistName": "KANYE-WEST",
                "trackName": "Bad-News!",
                "collectionName": "808s & Heartbreak",
                "artworkUrl100": "https://art.example/match/100x100bb.jpg",
            },
        ]
    }

    candidates = extract_itunes_candidates(
        payload, "Kanye West", "Bad News", "808s & Heartbreak"
    )

    assert candidates == [
        CoverCandidate("https://art.example/match/600x600bb.jpg", "itunes"),
        CoverCandidate("https://art.example/other/600x600bb.jpg", "itunes"),
    ]


@pytest.mark.asyncio
async def test_itunes_search_uses_encoded_params_and_user_agent() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"results": []}, request=request)

    candidates = await search_itunes_covers(
        "Kanye West",
        "Bad News",
        "808s & Heartbreak",
        transport=httpx.MockTransport(handler),
    )

    assert candidates == []
    assert len(requests) == 1
    request = requests[0]
    assert request.url.scheme == "https"
    assert request.url.host == "itunes.apple.com"
    assert dict(request.url.params) == {
        "term": "Kanye West Bad News",
        "entity": "song",
        "limit": "5",
        "media": "music",
    }
    assert request.headers["user-agent"]
