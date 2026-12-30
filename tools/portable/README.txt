FORGE PORTABLE TEST
===================

Tests whether FORGE works and is safe on this computer.

  1. Copy this whole folder to the computer, or leave it on the USB stick.
  2. Double-click RUN-FORGE-TEST.cmd
  3. Wait. The report opens by itself and is saved in the "results" folder.

You need 64-bit Windows 10 (1803 or newer) or Windows 11 on Intel or AMD, 4 GB of memory and 1.5 GB of free space.
You do not need Python, an internet connection, administrator rights or an AI model.

Results
  PASSED      every test that can run here ran and passed
  UNSTABLE    some tests failed first and passed when repeated
  FAILED      at least one test failed twice, or a basic check failed
  INCOMPLETE  the test was stopped, or a part of it did not finish

What it does to the computer
  It works in a temporary folder and removes it at the end. The tests use the processor and memory for a while, start and stop
  their own browser, and try to break out of FORGE's sandbox. One test sends 1000 tiny network packets to an address that is
  reserved for documentation and belongs to nobody. Use it only on computers you own or are allowed to test.
  If the window is closed early, a folder named forge-portable-... can stay in %LOCALAPPDATA%\Temp. You can delete it.

What the report contains
  Processor, memory and Windows version, test results, one test picture. The user name, computer name and home folder are removed.
  Nothing is sent anywhere. results\index.html lists all computers tested from this folder.

If Windows blocks it
  The kit is not signed. If you downloaded it, Windows can ask before it starts. Smart App Control, a company policy or an
  antivirus can block it completely. Do not switch protection off; test on another computer.
