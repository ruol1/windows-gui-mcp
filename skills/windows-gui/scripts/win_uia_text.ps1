param(
    [Parameter(Mandatory = $true)]
    [Int64]$Hwnd,
    [int]$MaxChars = 30000,
    [int]$MaxNodes = 3000,
    [int]$TimeoutMs = 8000,
    [switch]$IncludeLinks,
    [switch]$IncludeChrome
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

# Align standalone UIA BoundingRectangle output with physical Per-Monitor V2 DPI coordinates.
try {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class WinGuiUiaTextDpi {
    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool SetProcessDpiAwarenessContext(IntPtr dpiContext);
    [DllImport("shcore.dll")]
    private static extern int SetProcessDpiAwareness(int awareness);
    [DllImport("user32.dll")]
    private static extern bool SetProcessDPIAware();
    public static void Enable() {
        try { if (SetProcessDpiAwarenessContext(new IntPtr(-4))) return; } catch {}
        try { if (SetProcessDpiAwareness(2) == 0) return; } catch {}
        try { SetProcessDPIAware(); } catch {}
    }
}
'@
    [WinGuiUiaTextDpi]::Enable()
} catch {}

Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes

$sw = [System.Diagnostics.Stopwatch]::StartNew()
$walker = [System.Windows.Automation.TreeWalker]::ContentViewWalker

$CT_Document  = [System.Windows.Automation.ControlType]::Document
$CT_Text      = [System.Windows.Automation.ControlType]::Text
$CT_Edit      = [System.Windows.Automation.ControlType]::Edit
$CT_Hyperlink = [System.Windows.Automation.ControlType]::Hyperlink
$CT_ListItem  = [System.Windows.Automation.ControlType]::ListItem
$CT_TreeItem  = [System.Windows.Automation.ControlType]::TreeItem
$CT_DataItem  = [System.Windows.Automation.ControlType]::DataItem
$CT_Header    = [System.Windows.Automation.ControlType]::HeaderItem
$CT_TitleBar  = [System.Windows.Automation.ControlType]::TitleBar
$CT_MenuBar   = [System.Windows.Automation.ControlType]::MenuBar
$CT_ToolBar   = [System.Windows.Automation.ControlType]::ToolBar
$CT_Tab       = [System.Windows.Automation.ControlType]::Tab
$CT_TabItem   = [System.Windows.Automation.ControlType]::TabItem
$CT_ScrollBar = [System.Windows.Automation.ControlType]::ScrollBar
$CT_Button    = [System.Windows.Automation.ControlType]::Button

$TextPat  = [System.Windows.Automation.TextPattern]::Pattern
$ValuePat = [System.Windows.Automation.ValuePattern]::Pattern

$chromeAids = @("Minimize", "Maximize", "Close", "Minimize-Restore", "Maximize-Restore", "TitleBar", "SystemMenuBar")
$chromeNames = @("Minimize", "Maximize", "Close", "Restore", "System")

function Get-ElementTextPattern($el, [int]$limit) {
    try {
        $pat = $null
        if ($el.TryGetCurrentPattern($TextPat, [ref]$pat) -and $pat -ne $null) {
            $range = $pat.DocumentRange
            if ($range -ne $null) {
                $txt = $range.GetText($limit)
                if ($null -ne $txt) {
                    return $txt
                }
            }
        }
    } catch {}
    return $null
}

function Get-ElementValue($el) {
    try {
        $pat = $null
        if ($el.TryGetCurrentPattern($ValuePat, [ref]$pat) -and $pat -ne $null) {
            return $pat.Current.Value
        }
    } catch {}
    return $null
}

function Find-DocumentRoots($rootEl) {
    $docs = New-Object System.Collections.Generic.List[object]
    $queue = New-Object System.Collections.Generic.Queue[object]
    $queue.Enqueue(@($rootEl, 0))
    $visited = 0
    while ($queue.Count -gt 0 -and $visited -lt 1200 -and $sw.ElapsedMilliseconds -lt ($TimeoutMs / 2)) {
        $pair = $queue.Dequeue()
        $cur = $pair[0]
        $depth = $pair[1]
        $visited++
        try {
            $ct = $cur.Current.ControlType
            if ($ct -eq $CT_Document) {
                if (-not $cur.Current.IsOffscreen) {
                    $docs.Add($cur)
                    continue
                }
            }
            if (-not $IncludeChrome -and ($ct -eq $CT_TitleBar -or $ct -eq $CT_MenuBar -or $ct -eq $CT_ToolBar -or $ct -eq $CT_Tab -or $ct -eq $CT_TabItem -or $ct -eq $CT_ScrollBar)) {
                continue
            }
            if ($depth -lt 12) {
                $child = $walker.GetFirstChild($cur)
                while ($null -ne $child -and $visited -lt 1200) {
                    $queue.Enqueue(@($child, $depth + 1))
                    $child = $walker.GetNextSibling($child)
                }
            }
        } catch {}
    }
    return $docs.ToArray()
}

function Get-BestDocumentBounds($docList) {
    $best = $null
    $bestArea = 0
    foreach ($d in $docList) {
        try {
            $r = $d.Current.BoundingRectangle
            if ($null -ne $r -and -not [Double]::IsInfinity($r.Width) -and -not [Double]::IsInfinity($r.Height) -and -not [Double]::IsNaN($r.Width) -and -not [Double]::IsNaN($r.Height)) {
                $w = [int][Math]::Round($r.Width)
                $h = [int][Math]::Round($r.Height)
                if ($w -ge 80 -and $h -ge 80) {
                    $area = $w * $h
                    if ($area -gt $bestArea) {
                        $bestArea = $area
                        $best = @([int][Math]::Round($r.X), [int][Math]::Round($r.Y), $w, $h)
                    }
                }
            }
        } catch {}
    }
    return $best
}

try {
    $root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]$Hwnd)
    if ($null -eq $root) {
        @{ ok = $false; error = "AutomationElement.FromHandle returned null for HWND $Hwnd" } | ConvertTo-Json -Compress
        exit 1
    }

    $title = ""
    try { $title = $root.Current.Name } catch {}

    $docRoots = @()
    if (-not $IncludeChrome) {
        $foundDocs = @(Find-DocumentRoots $root | Where-Object { $_ -is [System.Windows.Automation.AutomationElement] })
        if ($foundDocs.Count -gt 0) {
            $docRoots = $foundDocs
        }
    }
    $docBounds = Get-BestDocumentBounds $docRoots

    $scanRoots = if ($docRoots.Count -gt 0) { $docRoots } else { @($root) }
    $sourceScope = if ($docRoots.Count -gt 0) { "document" } else { "window" }

    $textPatternChunks = New-Object System.Collections.Generic.List[string]
    $walkChunks = New-Object System.Collections.Generic.List[string]
    $links = New-Object System.Collections.Generic.List[object]
    $seenLinks = New-Object System.Collections.Generic.HashSet[string]
    $seenLines = New-Object System.Collections.Generic.HashSet[string]

    $nodesVisited = 0
    $budgetHit = $false

    # Pass 1: Try direct TextPattern on Document roots (covers Chrome/Edge/Word/PDF/Electron/Win11 Notepad)
    $seenTp = New-Object System.Collections.Generic.HashSet[string]
    foreach ($sr in $scanRoots) {
        $tpText = Get-ElementTextPattern $sr ($MaxChars + 2000)
        if ($tpText -and $tpText.Trim().Length -gt 0) {
            if ($seenTp.Add($tpText.Trim())) {
                $textPatternChunks.Add($tpText)
            }
        }
    }

    # Pass 2: Walk content tree for links (always if -IncludeLinks) AND text only if Pass 1 got nothing
    $needTextWalk = ($textPatternChunks.Count -eq 0)
    $needWalk = $needTextWalk -or $IncludeLinks

    if ($needWalk) {
        foreach ($sr in $scanRoots) {
            $stack = New-Object System.Collections.Generic.Stack[object]
            $stack.Push(@($sr, 0))
            while ($stack.Count -gt 0) {
                if ($nodesVisited -ge $MaxNodes -or $sw.ElapsedMilliseconds -ge $TimeoutMs) {
                    $budgetHit = $true
                    break
                }
                $pair = $stack.Pop()
                $el = $pair[0]
                $depth = $pair[1]
                $nodesVisited++

                try {
                    $ct = $el.Current.ControlType
                    if (-not $IncludeChrome -and $sourceScope -eq "window") {
                        if ($ct -eq $CT_TitleBar -or $ct -eq $CT_MenuBar -or $ct -eq $CT_ScrollBar) {
                            continue
                        }
                        $aid = $el.Current.AutomationId
                        if ($aid -and ($chromeAids -contains $aid)) {
                            continue
                        }
                    }

                    # Collect links
                    if ($IncludeLinks -and $ct -eq $CT_Hyperlink) {
                        $lname = ($el.Current.Name -as [string])
                        if ($null -eq $lname) { $lname = "" }
                        $lname = $lname.Trim()
                        $lurl = Get-ElementValue $el
                        if ($null -ne $lurl) { $lurl = $lurl.Trim() } else { $lurl = "" }
                        if ($lname.Length -gt 0 -or $lurl.Length -gt 0) {
                            $lkey = "$lname||$lurl"
                            if ($seenLinks.Add($lkey)) {
                                $links.Add([ordered]@{ text = $lname; url = $lurl })
                            }
                        }
                    }

                    # Collect text if TextPattern at root didn't yield body
                    if ($needTextWalk) {
                        if ($ct -eq $CT_Edit -or $ct -eq $CT_Document) {
                            $etp = Get-ElementTextPattern $el ($MaxChars + 2000)
                            if ($etp -and $etp.Trim().Length -gt 0) {
                                if ($seenTp.Add($etp.Trim())) {
                                    $textPatternChunks.Add($etp)
                                }
                                # If this Edit/Document gave a TextPattern block and we don't need links inside it, skip children
                                if (-not $IncludeLinks) {
                                    continue
                                }
                            } else {
                                $eval = Get-ElementValue $el
                                if ($eval -and $eval.Trim().Length -gt 0) {
                                    $vclean = $eval.Trim()
                                    if ($seenLines.Add("V:" + $vclean)) {
                                        $walkChunks.Add($vclean)
                                    }
                                }
                            }
                        } elseif ($ct -eq $CT_Text -or $ct -eq $CT_Hyperlink -or $ct -eq $CT_Header) {
                            $nm = ($el.Current.Name -as [string])
                            if ($nm -and $nm.Trim().Length -gt 0) {
                                $nclean = $nm.Trim()
                                $walkChunks.Add($nclean)
                            }
                        } elseif ($ct -eq $CT_ListItem -or $ct -eq $CT_TreeItem -or $ct -eq $CT_DataItem) {
                            $nm = ($el.Current.Name -as [string])
                            if ($nm -and $nm.Trim().Length -gt 0) {
                                # Only emit container Name if it has no Text children (avoid duplicating every row)
                                $firstC = $null
                                try { $firstC = $walker.GetFirstChild($el) } catch {}
                                if ($null -eq $firstC) {
                                    $walkChunks.Add($nm.Trim())
                                }
                            }
                        }
                    }

                    if ($depth -lt 25) {
                        $children = New-Object System.Collections.Generic.List[object]
                        $c = $walker.GetFirstChild($el)
                        while ($null -ne $c -and ($nodesVisited + $children.Count) -lt ($MaxNodes + 200)) {
                            $children.Add($c)
                            $c = $walker.GetNextSibling($c)
                        }
                        # Push in reverse so DFS pops in natural visual/document reading order
                        for ($i = $children.Count - 1; $i -ge 0; $i--) {
                            $stack.Push(@($children[$i], $depth + 1))
                        }
                    }
                } catch {}
            }
            if ($budgetHit) { break }
        }
    }

    $method = "uia_tree"
    $rawText = ""
    $tpJoined = ($textPatternChunks -join "`n").Trim()
    $walkJoined = ($walkChunks -join "`n").Trim()

    if ($tpJoined.Length -gt 0 -and ($tpJoined.Length -ge $walkJoined.Length -or $walkJoined.Length -lt 40)) {
        $method = "uia_text_pattern"
        $rawText = $tpJoined
    } elseif ($walkJoined.Length -gt 0) {
        $method = "uia_tree"
        $rawText = $walkJoined
    }

    # Normalize Windows CRLF, strip U+FFFC embedded object placeholders, and collapse excessive blank lines
    if ($rawText.Length -gt 0) {
        $rawText = $rawText.Replace([char]0xFFFC, " ")
        $rawText = $rawText -replace "`r`n", "`n"
        $rawText = $rawText -replace "`r", "`n"
        $rawText = $rawText -replace "[ `t]+`n", "`n"
        $rawText = $rawText -replace "`n{3,}", "`n`n"
        $rawText = $rawText.Trim()
    }

    $totalChars = $rawText.Length
    $truncated = $false
    if ($totalChars -gt $MaxChars) {
        $rawText = $rawText.Substring(0, $MaxChars)
        $truncated = $true
    }

    $out = [ordered]@{
        ok            = $true
        method        = $method
        scope         = $sourceScope
        document_count = $docRoots.Count
        document_bounds = $docBounds
        window_title  = $title
        elapsed_ms    = [Math]::Round($sw.Elapsed.TotalMilliseconds, 1)
        nodes_visited = $nodesVisited
        budget_hit    = $budgetHit
        char_count    = $rawText.Length
        total_chars   = $totalChars
        truncated     = $truncated
        text          = $rawText
        link_count    = $links.Count
        links         = $links.ToArray()
    }
    $out | ConvertTo-Json -Depth 5 -Compress
    exit 0
} catch {
    @{ ok = $false; error = $_.Exception.Message } | ConvertTo-Json -Compress
    exit 1
}
