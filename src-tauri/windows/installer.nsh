; DramaTools 安装钩子：覆盖前清理残留 sidecar，安装后把关键文件缺失从「静默失败」变成可定位错误。
; 该文件只被 Tauri NSIS 安装器 include，不参与应用运行时。

!include nsDialogs.nsh
!include LogicLib.nsh
!include FileFunc.nsh
!include StrFunc.nsh
${StrRep}
; StrLoc 由 vendored 模板在 include 钩子前声明，这里不再重复声明。

; 编译期常量：避免在多次 StrRep 调用之间依赖寄存器值。
!define DT_BACKSLASH "\"

Var DTDataDirectory
Var DTDataDirectoryInput
Var DTDataDirectoryBrowse
Var DTProbeFile
Var DTProbeResult
Var DTProbeRaw
Var DTProbeTmp

; 从 JSON 指针提取 active_path 并校验目录仍含数据库。
; 指针由后端以 UTF-8 写入；非 ASCII 路径在 NSIS 下会按 ANSI 解码成乱码，
; 随后的 dramatools.db 存在性校验会失败并静默回退，不会预填坏路径。
Function DTReadActivePathJson
  StrCpy $DTProbeResult ""
  IfFileExists "$DTProbeFile" 0 dtReadJsonDone
  ClearErrors
  FileOpen $0 "$DTProbeFile" r
  IfErrors dtReadJsonDone
  FileRead $0 $DTProbeRaw
  FileClose $0
  ${StrRep} $DTProbeRaw $DTProbeRaw "$\r$\n" ""
  ${StrRep} $DTProbeRaw $DTProbeRaw "$\r" ""
  ${StrRep} $DTProbeRaw $DTProbeRaw "$\n" ""
  ; 后端生成的 JSON 中 active_path 固定是第一个键，格式 {"active_path": "..."}
  ${StrLoc} $1 $DTProbeRaw '"active_path": "' ">"
  StrCmp $1 "" dtReadJsonDone
  IntOp $1 $1 - 1
  IntOp $1 $1 + 16
  StrCpy $DTProbeRaw $DTProbeRaw "" $1
  ${StrLoc} $1 $DTProbeRaw '"' ">"
  StrCmp $1 "" dtReadJsonDone
  IntOp $1 $1 - 1
  StrCpy $DTProbeTmp $DTProbeRaw $1
  ; JSON 里的路径分隔符是转义过的双反斜杠
  ${StrRep} $DTProbeTmp $DTProbeTmp "${DT_BACKSLASH}${DT_BACKSLASH}" "${DT_BACKSLASH}"
  IfFileExists "$DTProbeTmp\dramatools.db" 0 dtReadJsonDone
  StrCpy $DTProbeResult $DTProbeTmp
dtReadJsonDone:
FunctionEnd

; 从安装器选择文件（UTF-16）读取目录并校验数据库存在。
Function DTReadChoiceFile
  StrCpy $DTProbeResult ""
  IfFileExists "$DTProbeFile" 0 dtReadChoiceDone
  ClearErrors
  FileOpen $0 "$DTProbeFile" r
  IfErrors dtReadChoiceDone
  FileRead $0 $DTProbeRaw
  FileClose $0
  ${StrRep} $DTProbeRaw $DTProbeRaw "$\r$\n" ""
  ${StrRep} $DTProbeRaw $DTProbeRaw "$\r" ""
  ${StrRep} $DTProbeRaw $DTProbeRaw "$\n" ""
  StrCmp $DTProbeRaw "" dtReadChoiceDone
  IfFileExists "$DTProbeRaw\dramatools.db" 0 dtReadChoiceDone
  StrCpy $DTProbeResult $DTProbeRaw
dtReadChoiceDone:
FunctionEnd

!macro NSIS_HOOK_PREFINISHPAGE
  ; 数据位置页由 vendored 安装器模板紧跟在安装目录页之后，这里只补充完成页提示。
  ; 文本必须是编译期常量，不能引用运行期变量。
  !define MUI_FINISHPAGE_TEXT "如更改了数据位置，首次启动会自动迁移数据，迁移期间请保持应用打开。$\r$\nIf you changed the data location, data will be migrated automatically on first launch; keep the app open during migration."
!macroend

Function DTDataDirectoryPageCreate
  ; 静默 /S 由 NSIS 自动跳过自定义页；被动 /P 需要手动跳过。
  ; 不能直接引用 $PassiveMode：它在模板中晚于 hooks include 声明，会编译失败。
  ${GetOptions} $CMDLINE "/P" $0
  ${IfNot} ${Errors}
    Abort
  ${EndIf}

  nsDialogs::Create 1018
  Pop $0
  ${If} $0 == error
    Abort
  ${EndIf}
  ${NSD_CreateLabel} 0 0 100% 22u "数据位置 / Data location"
  Pop $0
  ${NSD_CreateLabel} 0 25u 100% 30u "留空使用默认位置；此前使用过的数据位置会自动填入。$\r$\nLeave blank to use the default location; your previous data location is filled in automatically."
  Pop $0
  ${NSD_CreateText} 0 58u 77% 13u ""
  Pop $DTDataDirectoryInput
  ${NSD_CreateButton} 79% 58u 21% 14u "浏览… / Browse"
  Pop $DTDataDirectoryBrowse
  ${NSD_OnClick} $DTDataDirectoryBrowse DTDataDirectoryBrowseClick

  ; 预填当前数据位置，覆盖安装默认保留用户选择。来源按可靠性排序：
  ; 1) 后端每次启动写的纯文本副本（UTF-16，中文路径可靠）
  ; 2) 后端稳定 JSON 指针（首次升级时 txt 尚不存在）
  ; 3) 旧版指针（记录仍在旧应用数据目录里的用户）
  ; 4) 旧版安装器选择文件（指针丢失但选择文件残留）
  ; 所有来源都要求目录仍含数据库，避免预填已删除的目录导致后端启动失败。
  StrCpy $DTProbeFile "$APPDATA\DramaTools\active-path.txt"
  Call DTReadChoiceFile
  StrCmp $DTProbeResult "" 0 dtPrefillFound
  StrCpy $DTProbeFile "$APPDATA\DramaTools\data-location.json"
  Call DTReadActivePathJson
  StrCmp $DTProbeResult "" 0 dtPrefillFound
  StrCpy $DTProbeFile "$APPDATA\com.dramatools.desktop\data-location.json"
  Call DTReadActivePathJson
  StrCmp $DTProbeResult "" 0 dtPrefillFound
  StrCpy $DTProbeFile "$APPDATA\com.dramatools.desktop\data-location-choice.txt"
  Call DTReadChoiceFile
  StrCmp $DTProbeResult "" 0 dtPrefillFound
  StrCpy $DTProbeFile "$INSTDIR\data-location-choice.txt"
  Call DTReadChoiceFile
  StrCmp $DTProbeResult "" 0 dtPrefillFound
  ; 旧产品名（dramatear）时代的指针：应用目录 rename 迁移未发生时会遗留在这里
  StrCpy $DTProbeFile "$APPDATA\com.dramatear.desktop\data-location.json"
  Call DTReadActivePathJson
  StrCmp $DTProbeResult "" 0 dtPrefillFound
  StrCpy $DTProbeFile "$APPDATA\com.dramatear.desktop\data-location-choice.txt"
  Call DTReadChoiceFile
  StrCmp $DTProbeResult "" 0 dtPrefillFound
  ; 注册表兜底：与安装目录同一机制，上次安装时 Leave 页写入
  ReadRegStr $DTProbeResult HKCU "${MANUPRODUCTKEY}" "DataLocation"
  StrCmp $DTProbeResult "" dtDataDirectoryNoStableChoice
  IfFileExists "$DTProbeResult\dramatools.db" 0 dtDataDirectoryNoStableChoice
  Goto dtPrefillFound
dtPrefillFound:
  ${NSD_SetText} $DTDataDirectoryInput "$DTProbeResult"
  Goto dtDataDirectoryPageShow

dtDataDirectoryNoStableChoice:
  ; 首次安装默认让数据跟随安装盘；已有 pointer（稳定路径或旧路径）或用户已输入内容时不覆盖。
  ${If} $DTDataDirectory == ""
    ${IfNot} ${FileExists} "$APPDATA\DramaTools\data-location.json"
      ${IfNot} ${FileExists} "$APPDATA\com.dramatools.desktop\data-location.json"
        ${GetParent} "$INSTDIR" $0
        ${If} $0 != ""
          ${NSD_SetText} $DTDataDirectoryInput "$0\DramaToolsData"
        ${EndIf}
      ${EndIf}
    ${EndIf}
  ${Else}
    ${NSD_SetText} $DTDataDirectoryInput "$DTDataDirectory"
  ${EndIf}

dtDataDirectoryPageShow:

  nsDialogs::Show
FunctionEnd

Function DTDataDirectoryBrowseClick
  ${NSD_GetText} $DTDataDirectoryInput $0
  nsDialogs::SelectFolderDialog "选择数据位置 / Select data location" "$0"
  Pop $1
  StrCmp $1 "error" dtDataDirectoryBrowseDone
  StrCmp $1 "" dtDataDirectoryBrowseDone
  ${NSD_SetText} $DTDataDirectoryInput "$1"
dtDataDirectoryBrowseDone:
FunctionEnd

Function DTDataDirectoryPageLeave
  ${NSD_GetText} $DTDataDirectoryInput $DTDataDirectory
  ${If} $DTDataDirectory == ""
    DetailPrint "数据位置使用当前/默认位置 / Using the current/default data location"
    Goto dtDataDirectoryClearChoice
  ${EndIf}
  GetFullPathName $DTDataDirectory "$DTDataDirectory"
  ; 后端统一存正斜杠；同时避免安装目录校验受分隔符写法影响。
  ${StrRep} $DTDataDirectory $DTDataDirectory "${DT_BACKSLASH}" "/"

  ; 数据目录落在安装目录内会在卸载/升级清理安装目录时被一并删除。
  ${StrRep} $1 "$INSTDIR" "${DT_BACKSLASH}" "/"
  StrCpy $1 "$1/"
  StrCpy $2 "$DTDataDirectory/"
  ${StrLoc} $3 "$2" "$1" ">"
  ${If} $3 == "1"
    MessageBox MB_ICONEXCLAMATION|MB_OK "数据位置不能放在安装目录内 / Data location cannot be inside the install directory"
    Abort
  ${EndIf}

  ${StrRep} $0 "$APPDATA" "${DT_BACKSLASH}" "/"
  StrCpy $1 "$0/com.dramatools.desktop"
  IfFileExists "$APPDATA\com.dramatools.desktop\data-location.json" dtExistingDataPathChoice dtFirstDataPathChoice
dtFirstDataPathChoice:
  StrCmp /I $DTDataDirectory $1 dtDataDirectoryClearChoice
dtExistingDataPathChoice:

  ; 已含数据库的目录是用户旧数据，允许接管；后端会直接切换指针，不复制覆盖。
  IfFileExists "$DTDataDirectory\dramatools.db" dtDataDirectoryEmpty
  FindFirst $R0 $R1 "$DTDataDirectory\*.*"
  IfErrors dtDataDirectoryEmpty
  StrCmp $R1 "." dtDataDirectoryFindNext
  StrCmp $R1 ".." dtDataDirectoryFindNext
  FindClose $R0
  MessageBox MB_ICONEXCLAMATION|MB_OK "请选择空文件夹 / Choose an empty folder."
  Abort
dtDataDirectoryFindNext:
  FindNext $R0 $R1
  IfErrors dtDataDirectoryClose
  StrCmp $R1 "." dtDataDirectoryFindNext
  StrCmp $R1 ".." dtDataDirectoryFindNext
  FindClose $R0
  MessageBox MB_ICONEXCLAMATION|MB_OK "请选择空文件夹 / Choose an empty folder."
  Abort
dtDataDirectoryClose:
  FindClose $R0
dtDataDirectoryEmpty:

  ; 写两处：提权安装时 $APPDATA 可能落到管理员配置目录或被策略拦截，用户态后端读不到；
  ; $INSTDIR 是用户刚选定的安装位置，且 frozen sidecar 会从 exe 所在目录兜底读取。
  ; 先清错误标志，避免前面的目录遍历结果让 FileOpen 的 IfErrors 误判。
  ClearErrors
  CreateDirectory "$INSTDIR"
  FileOpen $0 "$INSTDIR\data-location-choice.txt.tmp" w
  IfErrors dtDataDirectoryWriteFailed
  FileWriteUTF16LE /BOM $0 "$DTDataDirectory"
  FileClose $0
  ; FileClose 成功会清掉 FileWrite 的错误标志，磁盘满等写入失败只剩空文件；
  ; FileRead 读到 EOF（空文件）会置错误标志，用它做零字节兜底检测。
  ClearErrors
  FileOpen $0 "$INSTDIR\data-location-choice.txt.tmp" r
  IfErrors dtDataDirectoryWriteFailed
  FileRead $0 $1
  IfErrors dtDataDirectoryWriteFailed
  FileClose $0
  Rename "$INSTDIR\data-location-choice.txt.tmp" "$INSTDIR\data-location-choice.txt"
  IfErrors dtDataDirectoryWriteFailed

  CreateDirectory "$APPDATA\com.dramatools.desktop"
  FileOpen $0 "$APPDATA\com.dramatools.desktop\data-location-choice.txt.tmp" w
  IfErrors dtDataDirectoryWriteFailed
  FileWriteUTF16LE /BOM $0 "$DTDataDirectory"
  FileClose $0
  ClearErrors
  FileOpen $0 "$APPDATA\com.dramatools.desktop\data-location-choice.txt.tmp" r
  IfErrors dtDataDirectoryWriteFailed
  FileRead $0 $1
  IfErrors dtDataDirectoryWriteFailed
  FileClose $0
  Rename "$APPDATA\com.dramatools.desktop\data-location-choice.txt.tmp" "$APPDATA\com.dramatools.desktop\data-location-choice.txt"
  IfErrors dtDataDirectoryWriteFailed

  DetailPrint "数据位置 / Data location: $DTDataDirectory"
  ; 注册表持久化：下次覆盖安装与安装目录一样自动预填，无需用户重复选择
  WriteRegStr HKCU "${MANUPRODUCTKEY}" "DataLocation" "$DTDataDirectory"
  ; 写入成功后必须跳过下方的清理标签，否则刚保存的选择会被立即删除。
  Goto dtDataDirectoryUnchanged

dtDataDirectoryWriteFailed:
  ; 只清理半成品临时文件；另一路若已写成功，它的最终文件仍可让后端读到用户选择。
  Delete "$INSTDIR\data-location-choice.txt.tmp"
  Delete "$APPDATA\com.dramatools.desktop\data-location-choice.txt.tmp"
  MessageBox MB_ICONSTOP|MB_OK "无法写入数据位置选择，请重试或更换目录 / Failed to save data location, please retry"
  Abort

dtDataDirectoryClearChoice:
  Delete "$INSTDIR\data-location-choice.txt"
  Delete "$INSTDIR\data-location-choice.txt.tmp"
  Delete "$APPDATA\com.dramatools.desktop\data-location-choice.txt"
  Delete "$APPDATA\com.dramatools.desktop\data-location-choice.txt.tmp"
  ; 留空 = 使用默认位置：清掉旧选择值，避免下次安装误预填已废弃的目录
  DeleteRegValue HKCU "${MANUPRODUCTKEY}" "DataLocation"
dtDataDirectoryUnchanged:
FunctionEnd

!macro DT_WRITE_INSTALL_CHECK_MESSAGE
  FileOpen $9 "$TEMP\dramatools-install-check.log" w
  FileWrite $9 "$INSTDIR$\r$\n"
  FileWrite $9 "安装后自检失败：${DT_INSTALL_CHECK_MESSAGE}$\r$\n"
  FileClose $9
  DetailPrint "${DT_INSTALL_CHECK_MESSAGE}"
!macroend

!macro NSIS_HOOK_PREINSTALL
  ; 覆盖安装前先关闭旧主程序，再清理 sidecar。
  ; 只杀 sidecar 会让旧窗口继续运行并显示“本地服务已退出”，也会干扰新版本启动。
  DetailPrint "关闭正在运行的 DramaTools"
  nsExec::ExecToLog 'taskkill /F /IM dramatools.exe'
  Pop $0
  DetailPrint "关闭残留的本地服务"
  nsExec::ExecToLog 'taskkill /F /IM dramatools-backend.exe'
  Pop $0
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  ; 安装阶段写入的选择文件不在模板产物清单里，不先删掉会阻止卸载器移除 $INSTDIR。
  Delete "$INSTDIR\data-location-choice.txt"
  Delete "$INSTDIR\data-location-choice.txt.tmp"
!macroend

!macro NSIS_HOOK_POSTINSTALL
  ${IfNot} ${FileExists} "$INSTDIR\dramatools.exe"
    !define DT_INSTALL_CHECK_MESSAGE "缺少主程序 dramatools.exe；安装包可能不完整"
    !insertmacro DT_WRITE_INSTALL_CHECK_MESSAGE
    IfSilent dtPostInstallAbort
    MessageBox MB_ICONSTOP|MB_OK "DramaTools 安装不完整：缺少主程序。请重新下载安装包并校验 SHA-256。"
    dtPostInstallAbort:
    Abort
    !undef DT_INSTALL_CHECK_MESSAGE
  ${EndIf}

  ${IfNot} ${FileExists} "$INSTDIR\dramatools-backend.exe"
    !define DT_INSTALL_CHECK_MESSAGE "缺少后端 dramatools-backend.exe；安装包可能不完整"
    !insertmacro DT_WRITE_INSTALL_CHECK_MESSAGE
    IfSilent dtPostInstallBackendAbort
    MessageBox MB_ICONSTOP|MB_OK "DramaTools 安装不完整：缺少本地服务。请重新下载安装包并校验 SHA-256。"
    dtPostInstallBackendAbort:
    Abort
    !undef DT_INSTALL_CHECK_MESSAGE
  ${EndIf}
!macroend
