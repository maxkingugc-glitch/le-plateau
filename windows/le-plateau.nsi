; Installateur Windows de « Le plateau » (NSIS). Pas d'administrateur : tout va dans le profil.
; Les DONNÉES (~\Le plateau : base, clips, séries, clés) ne sont jamais touchées, ni à la mise à
; jour ni à la désinstallation. Compilé par windows/construire.sh.
Unicode true
!include "MUI2.nsh"

!ifndef VERSION
  !define VERSION "0.0"
!endif
!define NOM "Le plateau"

Name "${NOM}"
OutFile "${SORTIE}"
InstallDir "$LOCALAPPDATA\Programs\${NOM}"
RequestExecutionLevel user
SetCompressor /SOLID lzma
SetCompressorDictSize 64
BrandingText "${NOM} ${VERSION}"

!define MUI_ICON "${ICONE}"
!define MUI_UNICON "${ICONE}"
!define MUI_FINISHPAGE_RUN
!define MUI_FINISHPAGE_RUN_FUNCTION Lancer
!define MUI_FINISHPAGE_RUN_TEXT "Ouvrir ${NOM}"
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "French"

Function Lancer
  SetOutPath "$INSTDIR"
  Exec '"$INSTDIR\python\pythonw.exe" -E -s -B "$INSTDIR\lanceur.py"'
FunctionEnd

Section "Install"
  SetOutPath "$INSTDIR"
  File /r "${PAQUET}\*.*"
  File "${ICONE}"
  CreateDirectory "$SMPROGRAMS\${NOM}"
  CreateShortcut "$SMPROGRAMS\${NOM}\${NOM}.lnk" "$INSTDIR\python\pythonw.exe" \
    '-E -s -B "$INSTDIR\lanceur.py"' "$INSTDIR\icone.ico" 0 SW_SHOWNORMAL "" "${NOM}"
  CreateShortcut "$DESKTOP\${NOM}.lnk" "$INSTDIR\python\pythonw.exe" \
    '-E -s -B "$INSTDIR\lanceur.py"' "$INSTDIR\icone.ico" 0 SW_SHOWNORMAL "" "${NOM}"
  WriteUninstaller "$INSTDIR\Désinstaller.exe"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${NOM}" "DisplayName" "${NOM}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${NOM}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${NOM}" "DisplayIcon" "$INSTDIR\icone.ico"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${NOM}" "UninstallString" '"$INSTDIR\Désinstaller.exe"'
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${NOM}" "NoModify" 1
SectionEnd

Section "Uninstall"
  Delete "$DESKTOP\${NOM}.lnk"
  RMDir /r "$SMPROGRAMS\${NOM}"
  RMDir /r "$INSTDIR"
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${NOM}"
SectionEnd
