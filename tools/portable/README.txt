FORGE PORTABLE TEST
===================

Tests whether FORGE works and is safe on this computer.

  1. Copy this whole folder to the computer, or leave it on the USB stick.
  2. Double-click RUN-FORGE-TEST.cmd
  3. Wait (11 minutes on the laptop it was made on). The report opens by itself and is saved in the "results" folder, also as a PDF.

You need 64-bit Windows 10 (1803 or newer) or Windows 11 on Intel or AMD, 4 GB of memory and 1.5 GB of free space.
Close other programs first: with less than about 2 GB of free memory some tests are left out.
You do not need Python, an internet connection, administrator rights or an AI model.

Results
  PASSED      every test that can run here ran and passed
  UNSTABLE    some tests failed first and passed when repeated
  FAILED      at least one test failed twice, or a basic check failed
  BLOCKED     Windows refused to run files of the kit, so the sandbox could not be tested
  INCOMPLETE  the test was stopped, or a part of it did not finish

What it does to the computer
  It works in a temporary folder and removes it at the end. The tests use the processor and memory for a while, start and stop
  their own browser, and try to break out of FORGE's sandbox. One test sends 1000 tiny network packets to an address that is
  reserved for documentation and belongs to nobody. Use it only on computers you own or are allowed to test.
  If the window is closed early, a folder named forge-portable-... can stay in %LOCALAPPDATA%\Temp. You can delete it.

Results of several computers
  Use the same folder (or stick) on every computer. In "results" you find:
    all-computers.pdf / .html   overview of every test
    all-computers.csv           the same as a table for Excel
    PC-xxxxxx-...               one folder per test with report.pdf, report.html and report.json
  The code PC-xxxxxx stays the same for one computer, so two laptops of the same model can be told apart.
  Tested with separate copies? Collect the "results" folders in one place. This makes one overview of all of them:
    RUN-FORGE-TEST.cmd --combine "D:\collected" --out "D:\all-results"

What the report contains
  Maker and model, processor, memory, graphics, disks, BIOS and Windows version, power plan, antivirus and security settings,
  test results and one test picture. No serial numbers or network addresses. The user name, computer name and home folder are
  removed. Nothing is sent anywhere.

If Windows blocks it
  The kit is not signed. If you downloaded it, Windows can ask before it starts. Smart App Control, a company policy or an
  antivirus can block it completely, or only some of its files. The report then says BLOCKED and names the files.
  Do not switch protection off; test on another computer. A BLOCKED report is useful too, so keep it.
