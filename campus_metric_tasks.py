"""Windows on-demand, fixed-action metric tasks. Only registration prompts for UAC."""
import os
import subprocess
import uuid

FAMILIES = ("IPv4", "IPv6")
VALUES = {"ethernet": (10, 150, "auto"), "wifi": (50, "auto")}
PS = r"\System32\WindowsPowerShell\v1.0\powershell.exe"


def identities(roles):
    result = {}
    for role in VALUES:
        adapter = roles.get(role)
        if (not adapter or adapter.virtual is not False or adapter.category != "physical-" + role
                or type(adapter.if_index) is not int or adapter.if_index <= 0):
            raise ValueError("physical adapter required")
        guid = str(uuid.UUID(adapter.guid))
        if not uuid.UUID(guid).int or guid in result.values():
            raise ValueError("invalid adapter GUID")
        result[adapter.if_index] = guid
    if len(result) != 2:
        raise ValueError("duplicate adapter")
    return result


def specs(roles):
    """Task actions contain only canonical GUIDs and fixed constants. No caller arguments."""
    ids = identities(roles)
    return {(roles[r].if_index, family, value):
            f"CampusReconnect.Route.{ids[roles[r].if_index]}.{family}.{value}"
            for r, values in VALUES.items() for family in FAMILIES for value in values}


# No dependency on the user's installation directory, environment modules or scripts.
_SETUP = r"""
$ErrorActionPreference='Stop'
$env:PSModulePath=[Environment]::SystemDirectory+'\WindowsPowerShell\v1.0\Modules'
$svc=New-Object -ComObject Schedule.Service
$svc.Connect()
$folder=$svc.GetFolder('\')
$sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$exe=[Environment]::SystemDirectory+'\WindowsPowerShell\v1.0\powershell.exe'
"""
_ACTION = r"""$ErrorActionPreference='Stop'
$env:PSModulePath=[Environment]::SystemDirectory+'\WindowsPowerShell\v1.0\Modules'
$a=@(Get-NetAdapter -Physical | Where-Object {([guid]$_.InterfaceGuid).ToString() -eq 'GUID_VALUE'})
if($a.Count -ne 1){exit 11}
$index=$a[0].ifIndex
Set-NetIPInterface -PolicyStore ActiveStore -InterfaceIndex $index -AddressFamily FAMILY_VALUE METRIC_VALUE -Confirm:$false -ErrorAction Stop
$x=Get-NetIPInterface -PolicyStore ActiveStore -InterfaceIndex $index -AddressFamily FAMILY_VALUE -ErrorAction Stop
if(!(CHECK_VALUE)){exit 12}
exit 0""".replace("\n", ";")

_TASKS = r"""
foreach($name in $names){
    $parts=$name.Split('.')
    $v=$parts[4]
    $metric='-InterfaceMetric '+$v
    $test='$x.InterfaceMetric -eq '+$v+' -and $x.AutomaticMetric -eq ''Disabled'''
    if($v -eq 'auto'){
        $metric='-AutomaticMetric Enabled'
        $test='$x.AutomaticMetric -eq ''Enabled'''
    }
    $body=$template.Replace('GUID_VALUE',$parts[2]).Replace('FAMILY_VALUE',$parts[3]).Replace('METRIC_VALUE',$metric).Replace('CHECK_VALUE',$test)
    $argsText='-NoProfile -NonInteractive -WindowStyle Hidden -Command '+[char]34+$body+[char]34
    if($install){
        $def=$svc.NewTask(0)
        $def.Principal.UserId=$sid
        $def.Principal.LogonType=3
        $def.Principal.RunLevel=1
        $def.Settings.AllowDemandStart=$true
        $def.Settings.DisallowStartIfOnBatteries=$false
        $def.Settings.StopIfGoingOnBatteries=$false
        $def.Settings.ExecutionTimeLimit='PT20S'
        $act=$def.Actions.Create(0)
        $act.Path=$exe
        $act.Arguments=$argsText
        $act.WorkingDirectory=[Environment]::SystemDirectory
        $acl='D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;GRGX;;;'+$sid+')'
        $null=$folder.RegisterTaskDefinition($name,$def,6,$sid,$null,3,$acl)
    }
    $task=$folder.GetTask($name)
    $d=$task.Definition
    $a=$d.Actions.Item(1)
    if(!$task.Enabled -or $d.Actions.Count -ne 1 -or $d.Triggers.Count -ne 0 -or $d.Principal.RunLevel -ne 1 -or $a.Path -ne $exe -or $a.Arguments -cne $argsText){exit 13}
}
"""


def task_script(names, install=False):
    template = _ACTION.replace("'", "''")
    return (_SETUP + "$names=@(" + ",".join("'" + n + "'" for n in names) + ")\n"
            + "$template='" + template + "'\n$install=$" + str(bool(install)).lower() + "\n" + _TASKS)


def _run(code, timeout=35):
    if os.name != "nt":
        return False
    try:
        p = subprocess.run([os.environ["SystemRoot"] + PS, "-NoProfile", "-NonInteractive",
                            "-Command", code], timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return p.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def register(roles):
    """Elevate only this static registration operation. Do not run any task."""
    names = tuple(specs(roles).values())
    script = task_script(names, install=True).replace("'", "''")
    launcher = ("$ErrorActionPreference='Stop'\n$code='" + script + "'\n"
                "$params='-NoProfile -NonInteractive -Command '+[char]34+$code+[char]34\n"
                "$p=Start-Process -FilePath ([Environment]::SystemDirectory+"
                "'\\WindowsPowerShell\\v1.0\\powershell.exe') -Verb RunAs -WindowStyle Hidden "
                "-ArgumentList $params -PassThru -Wait\nexit $p.ExitCode")
    return _run(launcher, timeout=150) and _run(task_script(names))


class TaskWriter:
    def __init__(self, roles, run=_run):
        self.tasks = specs(roles)
        self.run = run
        self.can_commit = lambda: True

    def ready(self):
        return self.run(task_script(self.tasks.values()))

    def reversible(self, changes):
        for change in changes:
            old = change["old"]
            auto = change["old_automatic"]
            if old is None or auto not in ("Enabled", "Disabled"):
                return False
            for value in (change["new"], "auto" if auto == "Enabled" else old):
                if (change["if_index"], change["family"], value) not in self.tasks:
                    return False
        return self.can_commit()

    def _set(self, index, family, value):
        name = self.tasks.get((index, family, value))
        if not name:
            return False
        return self.run(task_script([name]) + r"""
if($task.State -ne 3){exit 14}
$before=$task.LastRunTime
$null=$task.Run($null)
$sawRunning=$false
for($i=0; $i -lt 90; $i++){
    Start-Sleep -Milliseconds 250
    $last=$folder.GetTask($name)
    if($last.State -ne 3){$sawRunning=$true; continue}
    if($last.LastRunTime -gt $before){
        if($last.LastTaskResult -eq 0){exit 0}
        exit 15
    }
    if($sawRunning -and $last.LastRunTime -eq $before){break}
}
$last=$folder.GetTask($name)
if($last.State -eq 3 -and $last.LastRunTime -eq $before){
    $a=@(Get-NetAdapter -Physical | Where-Object {([guid]$_.InterfaceGuid).ToString() -eq $parts[2]})
    if($a.Count -ne 1){exit 16}
    $x=Get-NetIPInterface -PolicyStore ActiveStore -InterfaceIndex $a[0].ifIndex -AddressFamily $parts[3] -ErrorAction Stop
    if(($v -eq 'auto' -and $x.AutomaticMetric -eq 'Enabled') -or ($v -ne 'auto' -and $x.InterfaceMetric -eq [int]$v -and $x.AutomaticMetric -eq 'Disabled')){exit 0}
}
exit 16
""", timeout=35)

    def set_metric(self, index, family, metric):
        return self._set(index, family, metric)

    def restore_automatic(self, index, family):
        return self._set(index, family, "auto")


def local_roles():
    from tools import netdiag
    from campus_network import resolve_roles
    from campus_reconnect import _load_adapters_config

    return resolve_roles(netdiag.collect_health(netdiag.PowerShellRunner(timeout=10)),
                         _load_adapters_config())
