;; Installer hooks: the shell's own backend.
;;
;; The stock installer asks one executable to close — the shell — and then overwrites the
;; install directory in place. A self-hosted install has a second executable in that
;; directory, `binaries\soapbot-backend.exe`, and a running executable cannot be opened for
;; writing: the install stops on "Error opening file for writing" with the shell already
;; replaced. The shell stops its backend itself before an update it starts
;; (`on_before_exit` in main.rs), which leaves two ways in with no such step: a reinstall
;; by hand, and an update started by a shell older than that fix.
;;
;; The backend is ended by the same means the stock check uses — a Restart Manager session
;; with its executable registered, which reaches every process holding that file, and only
;; those — but without the question. The shell is asked first, with the stock question, so
;; there is one question, about the program the person works in; and because the stock
;; check runs right after this hook and stays quiet once nothing holds the executable, an
;; install cancelled at that question leaves the backend untouched.

!macro EndQuietly path
  !insertmacro RestartManager_StartSession $R0
  ${If} $R0 != ""
    !insertmacro RestartManager_RegisterFile $R0 "${path}"
    ${If} $0 = 0
      System::Call 'RSTRTMGR::RmGetList(p R0, *i .r1, *i .r2, p 0, *i .r3) i .r0'
      ; ERROR_SUCCESS means no running processes, ERROR_MORE_DATA means there're some
      ${If} $0 = ${ERROR_MORE_DATA}
        System::Call 'RSTRTMGR::RmShutdown(p R0, i ${RmForceShutdown}, p 0) i .r0'
      ${EndIf}
    ${EndIf}
    !insertmacro RestartManager_EndSession $R0
  ${EndIf}
!macroend

!macro NSIS_HOOK_PREINSTALL
  !insertmacro CheckIfAppIsRunning "$INSTDIR\${MAINBINARYNAME}.exe" "${PRODUCTNAME}"
  !insertmacro EndQuietly "$INSTDIR\binaries\soapbot-backend.exe"
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  !insertmacro CheckIfAppIsRunning "$INSTDIR\${MAINBINARYNAME}.exe" "${PRODUCTNAME}"
  !insertmacro EndQuietly "$INSTDIR\binaries\soapbot-backend.exe"
!macroend
