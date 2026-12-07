# Records docs/demo/demo.gif. Re-record after any change to the output it shows:
#   vhs docs/demo/demo.tape
# Requires vhs, and `barline` on PATH.

Output docs/demo/demo.gif
Set Shell bash
Set FontSize 19
Set Width 1360
Set Height 440
Set Padding 28
Set Theme "Catppuccin Mocha"
Set TypingSpeed 30ms

Hide
Type "source docs/demo/setup.sh" Enter
Sleep 2s
Show

Type "# A task is started. Run its check on this exact checkout:" Enter
Sleep 400ms
Type "barline --state ../session.json run --task demo --check content | summary" Enter
Sleep 1.5s
Type "barline --state ../session.json assess --task demo --outcome met --evidence 'read it' | summary" Enter
Sleep 1.5s
Type "barline --state ../session.json gate --task demo | summary" Enter
Sleep 2s
Type "# Now edit the file the check covered:" Enter
Sleep 400ms
Type "echo changed > source.txt" Enter
Sleep 600ms
Type "barline --state ../session.json gate --task demo | summary" Enter
Sleep 2s
Type "# The old pass no longer counts, and the gate says what to run next." Enter
Sleep 4s
