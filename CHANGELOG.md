# Changelog

What changed in each version, newest first.

## 1.2.5

- The settings button on the DJ page is a gear
- The settings show which version is running, with a link to its GitHub page
- On phones, the square on the stop button is in the middle
- Long song titles are shown in full on the decks and in the small bar at the bottom

## 1.2.4

- Sign out, or sign out every browser, in App settings. A browser stays signed in for 90 days after it last opened the page
- A damaged password file shows what to do instead of an error on every page
- Rescan works while a scan is running, and a scan that fails no longer shows as running
- A cover that was only half made is no longer shown
- Opening another mix note no longer throws away the one you are writing
- The add button works again after a song couldn't be added
- Every part is built from fixed versions, and each release runs all tests first

## 1.2.3

- Songs you move or rename keep their genre fixes, section fixes, stems and history
- A new song no longer gets the genre fix or cover of a deleted one
- A deleted song you put back in the music folder is found again
- If a song can't be deleted, the page says why
- An empty or missing music folder no longer empties a small library
- App settings shows how much room stem files of songs that left take up, and can delete them

## 1.2.2

- A song whose file is missing or damaged is left out, and another one plays instead of silence
- A damaged song no longer makes the music stutter
- Pressing play just as the last listener leaves starts the music
- The TV starts its sound again when it gets stuck while guests are there

## 1.2.1

- "New code" on the DJ page changes the party code and QR code during a party. Guests who are in stay in, blocked ones don't
- Votes and hypes of a new guest count after 3 minutes
- Someone who keeps typing wrong party codes or passwords no longer keeps others out
- More screens can ask to connect: type the number yours shows if it isn't in the list
- A full party no longer drops its first guests
- If you run a tunnel or proxy of your own for the guests' page, point it at `requests:9160` inside Docker, not at port 9160 of the computer

## 1.2.0

- A new colour shows on guests' phones within a second
- Speakers and Home Assistant can play the stream with a key instead of the password, `STREAM_KEY`

## 1.1.0

- Pick the colour of every page, the TV screen and the 3D sphere in App settings
- Links to the VPN provider list and to Rubber Band work again

## 1.0.0

The first version.

- A live DJ for your own music folder, with beat-matched mixes, in the browser
- Guests' page with requests, skip votes, fires, party jobs and a mystery song
- TV screen with the current song, a live view of each mix, jokes and party awards
- A password on the DJ page, which you choose when you first open it
- Extras: stem mixes and genre listening, YouTube links, a VPN for those downloads, and guests from outside your home
