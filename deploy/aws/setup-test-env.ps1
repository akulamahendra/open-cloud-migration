<#
.SYNOPSIS
Creates the OCM test environment in AWS: one private-by-default EC2 server running the
Docker Compose stack, and RDS databases to migrate between.

.DESCRIPTION
Resources (all tagged Project=<Prefix>, all in the default VPC):
  * <Prefix>-app SG: no inbound rules at all. You reach the server through SSM Session
    Manager (shell and port forwarding), so no SSH key or open port exists.
  * <Prefix>-db SG: PostgreSQL 5432 and MySQL 3306, only from the app SG.
  * IAM role/instance profile <Prefix>-ec2: SSM core, read RDS metadata, read only the
    RDS-managed master secrets (rds!db-*).
  * RDS (encrypted, not publicly accessible, TLS, password managed by Secrets Manager):
      <Prefix>-src-pg     PostgreSQL, database ocm_src (migration source)
      <Prefix>-dst-pg     PostgreSQL, database ocm_dst (same-engine destination)
      <Prefix>-dst-mysql  MySQL,      database ocm_dst (cross-engine destination)
  * EC2 <Prefix>-server: Amazon Linux 2023, encrypted gp3, IMDSv2 only. Its first-boot
    script (user-data.sh) clones the repository and starts the stack.

State goes to $HOME\.ocm-test-env.json. Remove everything with teardown-test-env.ps1.

.EXAMPLE
powershell -ExecutionPolicy Bypass -File deploy\aws\setup-test-env.ps1
#>
param(
    [string]$Region = 'us-east-1',
    [string]$Prefix = 'ocm-test',
    [string]$InstanceType = 't3.large',
    [string]$DbClass = 'db.t4g.micro',
    [string]$Repo = 'https://github.com/akulamahendra/open-cloud-migration.git',
    [string]$Ref = 'main',
    [switch]$SkipMySql
)
$ErrorActionPreference = 'Stop'
$env:AWS_DEFAULT_REGION = $Region
$env:AWS_PAGER = ''
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$tmp = Join-Path ([IO.Path]::GetTempPath()) "ocm-aws-$([guid]::NewGuid())"
New-Item -ItemType Directory $tmp | Out-Null

function Invoke-Aws {
    # Runs the AWS CLI; throws on failure so the script stops at the first error.
    $ErrorActionPreference = 'Continue'  # native stderr must not throw in Windows PowerShell
    $out = & aws.exe @args 2>&1 | ForEach-Object { "$_" }
    if ($LASTEXITCODE -ne 0) { throw "aws $($args -join ' ') failed: $out" }
    return ($out | Out-String).Trim()
}
function TryAws {
    $ErrorActionPreference = 'Continue'
    & aws.exe @args 2>$null | Out-String | ForEach-Object Trim
}
function Write-Json($name, $obj) {
    $path = Join-Path $tmp $name
    [IO.File]::WriteAllText($path, (ConvertTo-Json -InputObject $obj -Depth 10 -Compress))
    return "file://$path"
}
$tags = "Key=Project,Value=$Prefix"

Write-Host "== Account $(Invoke-Aws sts get-caller-identity --query Account --output text), region $Region"
$vpc = Invoke-Aws ec2 describe-vpcs --filters "Name=isDefault,Values=true" --query 'Vpcs[0].VpcId' --output text
if ($vpc -eq 'None') { throw 'No default VPC in this region' }
$subnets = (Invoke-Aws ec2 describe-subnets --filters "Name=vpc-id,Values=$vpc" "Name=default-for-az,Values=true" `
        --query 'Subnets[].SubnetId' --output text) -split '\s+'
$appSubnet = Invoke-Aws ec2 describe-subnets --filters "Name=vpc-id,Values=$vpc" "Name=availability-zone,Values=${Region}a" `
    "Name=default-for-az,Values=true" --query 'Subnets[0].SubnetId' --output text
if ($appSubnet -eq 'None') { $appSubnet = $subnets[0] }

# ----- security groups -------------------------------------------------------------------
function Get-Sg($name, $description) {
    $id = TryAws ec2 describe-security-groups --filters "Name=vpc-id,Values=$vpc" "Name=group-name,Values=$name" `
        --query 'SecurityGroups[0].GroupId' --output text
    if (-not $id -or $id -eq 'None') {
        $id = Invoke-Aws ec2 create-security-group --group-name $name --description $description --vpc-id $vpc `
            --tag-specifications "ResourceType=security-group,Tags=[{Key=Project,Value=$Prefix}]" `
            --query GroupId --output text
    }
    return $id
}
$appSg = Get-Sg "$Prefix-app" 'OCM test server - no inbound, SSM only'
$dbSg = Get-Sg "$Prefix-db" 'OCM test databases - from the OCM server only'
foreach ($port in 5432, 3306) {
    $perm = Write-Json "perm$port.json" @(@{ IpProtocol = 'tcp'; FromPort = $port; ToPort = $port
            UserIdGroupPairs = @(@{ GroupId = $appSg; Description = 'OCM server' }) })
    TryAws ec2 authorize-security-group-ingress --group-id $dbSg --ip-permissions $perm | Out-Null
}
Write-Host "== Security groups: app $appSg (no inbound), db $dbSg"

# ----- IAM role for the server -----------------------------------------------------------
$role = "$Prefix-ec2"
$account = Invoke-Aws sts get-caller-identity --query Account --output text
if (-not (TryAws iam get-role --role-name $role --query Role.Arn --output text)) {
    $trust = Write-Json trust.json @{ Version = '2012-10-17'; Statement = @(@{ Effect = 'Allow'
                Principal = @{ Service = 'ec2.amazonaws.com' }; Action = 'sts:AssumeRole' }) }
    Invoke-Aws iam create-role --role-name $role --assume-role-policy-document $trust --tags $tags | Out-Null
    Invoke-Aws iam attach-role-policy --role-name $role --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore | Out-Null
}
$policy = Write-Json policy.json @{ Version = '2012-10-17'; Statement = @(
        @{ Effect = 'Allow'; Action = @('rds:DescribeDBInstances'); Resource = '*' },
        @{ Effect = 'Allow'; Action = @('secretsmanager:GetSecretValue', 'secretsmanager:DescribeSecret')
            Resource = "arn:aws:secretsmanager:${Region}:${account}:secret:rds!db-*" },
        @{ Effect = 'Allow'; Action = @('ssm:GetParameter', 'ssm:PutParameter')
            Resource = "arn:aws:ssm:${Region}:${account}:parameter/$Prefix/*" }) }
Invoke-Aws iam put-role-policy --role-name $role --policy-name "$Prefix-databases" --policy-document $policy | Out-Null
if (-not (TryAws iam get-instance-profile --instance-profile-name $role --query InstanceProfile.Arn --output text)) {
    Invoke-Aws iam create-instance-profile --instance-profile-name $role --tags $tags | Out-Null
    Invoke-Aws iam add-role-to-instance-profile --instance-profile-name $role --role-name $role | Out-Null
    Start-Sleep 15  # a new instance profile takes a moment to become usable by EC2
}
Write-Host "== IAM role $role"

# ----- RDS databases ---------------------------------------------------------------------
$subnetGroup = "$Prefix-subnets"
if (-not (TryAws rds describe-db-subnet-groups --db-subnet-group-name $subnetGroup --query 'DBSubnetGroups[0].DBSubnetGroupName' --output text)) {
    Invoke-Aws rds create-db-subnet-group --db-subnet-group-name $subnetGroup `
        --db-subnet-group-description 'OCM test databases' --subnet-ids @subnets --tags $tags | Out-Null
}
$databases = @(
    @{ Id = "$Prefix-src-pg"; Engine = 'postgres'; Db = 'ocm_src' },
    @{ Id = "$Prefix-dst-pg"; Engine = 'postgres'; Db = 'ocm_dst' }
)
if (-not $SkipMySql) { $databases += @{ Id = "$Prefix-dst-mysql"; Engine = 'mysql'; Db = 'ocm_dst' } }
foreach ($d in $databases) {
    if (TryAws rds describe-db-instances --db-instance-identifier $d.Id --query 'DBInstances[0].DBInstanceStatus' --output text) {
        Write-Host "   $($d.Id) exists"; continue
    }
    Invoke-Aws rds create-db-instance --db-instance-identifier $d.Id --engine $d.Engine --db-name $d.Db `
        --db-instance-class $DbClass --allocated-storage 20 --storage-type gp3 --storage-encrypted `
        --master-username ocmadmin --manage-master-user-password `
        --no-publicly-accessible --vpc-security-group-ids $dbSg --db-subnet-group-name $subnetGroup `
        --backup-retention-period 0 --no-multi-az --no-deletion-protection `
        --auto-minor-version-upgrade --tags $tags | Out-Null
    Write-Host "   creating $($d.Id) ($($d.Engine))"
}

# ----- EC2 server ------------------------------------------------------------------------
$name = "$Prefix-server"
$instance = TryAws ec2 describe-instances --filters "Name=tag:Name,Values=$name" `
    "Name=instance-state-name,Values=pending,running,stopping,stopped" --query 'Reservations[0].Instances[0].InstanceId' --output text
if (-not $instance -or $instance -eq 'None') {
    $ami = Invoke-Aws ssm get-parameter --name /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64 `
        --query Parameter.Value --output text
    $userData = (Get-Content (Join-Path $here 'user-data.sh') -Raw).Replace('__REPO__', $Repo).Replace('__REF__', $Ref)
    $userDataFile = Join-Path $tmp 'user-data.sh'
    [IO.File]::WriteAllText($userDataFile, $userData.Replace("`r`n", "`n"))
    $disk = Write-Json disk.json @(@{ DeviceName = '/dev/xvda'; Ebs = @{ VolumeSize = 40; VolumeType = 'gp3'
                Encrypted = $true; DeleteOnTermination = $true } })
    $tagSpec = "ResourceType=instance,Tags=[{Key=Name,Value=$name},{$tags}]", "ResourceType=volume,Tags=[{$tags}]"
    for ($try = 1; ; $try++) {
        try {
            $instance = Invoke-Aws ec2 run-instances --image-id $ami --instance-type $InstanceType --subnet-id $appSubnet `
                --security-group-ids $appSg --iam-instance-profile Name=$role --associate-public-ip-address `
                --metadata-options 'HttpTokens=required,HttpEndpoint=enabled,HttpPutResponseHopLimit=2' `
                --block-device-mappings $disk --user-data "file://$userDataFile" `
                --tag-specifications @tagSpec --query 'Instances[0].InstanceId' --output text
            break
        } catch {
            if ($try -ge 6 -or $_ -notmatch 'instance profile|InvalidParameterValue') { throw }
            Start-Sleep 10
        }
    }
}
Write-Host "== Server $instance (first boot builds the stack: about 10-15 minutes)"

Write-Host '== Waiting for the databases (about 5-10 minutes)...'
foreach ($d in $databases) { Invoke-Aws rds wait db-instance-available --db-instance-identifier $d.Id | Out-Null }
Invoke-Aws ec2 wait instance-status-ok --instance-ids $instance | Out-Null

$state = [ordered]@{ region = $Region; prefix = $Prefix; instance = $instance; app_sg = $appSg; db_sg = $dbSg
    role = $role; subnet_group = $subnetGroup; databases = @($databases | ForEach-Object { $_.Id }) }
$stateFile = Join-Path $HOME '.ocm-test-env.json'
$state | ConvertTo-Json | Set-Content $stateFile
Remove-Item -Recurse -Force $tmp
Write-Host "== Ready. State: $stateFile"
Write-Host "   Shell:   aws ssm start-session --region $Region --target $instance"
Write-Host "   Web UI:  aws ssm start-session --region $Region --target $instance --document-name AWS-StartPortForwardingSession --parameters portNumber=8080,localPortNumber=8080"
