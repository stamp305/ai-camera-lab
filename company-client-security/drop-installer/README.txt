Security (CCTV Streaming + siren) drag-and-drop trial for a client that is a git clone.

1. Copy this whole folder to the branch machine (any place).
2. Double-click 1_install.command. Default client folder: /Applications/advice/ai-camera-client
   (if it is not there, it asks: drag the client folder into the window).
3. It: checks the spots in client_logic.py first (changes nothing if any is missing) -> backs up to
   <client>/.bak-security-<time> -> copies the files -> wires client_logic.py / requirements.txt /
   build_cython.py -> compiles -> installs the siren packages -> restarts the client.
4. Undo: double-click 2_undo.command (restores the newest backup).
Needs: Homebrew ffmpeg, Apple Silicon/macOS with VideoToolbox, a shop activated against the admin that has the Security build.
Nothing here is in git. NVR logins never leave the machine.
