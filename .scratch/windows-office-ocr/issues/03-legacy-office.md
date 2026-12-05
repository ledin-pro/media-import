# 03: Qualify legacy Office on native Windows

**Status:** resolved

**Blocked by:** None.

Test DOC, XLS and PPT independently with local `soffice`, temporary profile and safe synthetic files. Confirm expected text, supported structures, validation, and repeat. Do not register an application, update file associations, or perform a system installation without separate approval.

## Answer

Native `mxl-win`, published `media-import` 0.4.0, isolated LibreOffice 26.8.3.1 x64 administrative image. DOC, XLS and PPT each passed inspect, dry run, confirmed import, validation and resume, including expected text/structure and unchanged output. LibreOffice uninstall registration inventory was unchanged after extracting the image; the harness reported no default LibreOffice profile created and put `soffice` on the child process PATH only.
