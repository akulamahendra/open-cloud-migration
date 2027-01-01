<#
.SYNOPSIS
Deletes everything setup-test-env.ps1 created (server, databases, security groups, IAM
role). Database contents are deleted without a final snapshot.
#>
param([string]$Region = 'us-east-1', [string]$Prefix = 'ocm-test')
$ErrorActionPreference = 'Continue'
$env:AWS_DEFAULT_REGION = $Region
$env:AWS_PAGER = ''
function TryAws { & aws.exe @args 2>$null | Out-String | ForEach-Object Trim }

$instances = TryAws ec2 describe-instances --filters "Name=tag:Project,Values=$Prefix" `
    "Name=instance-state-name,Values=pending,running,stopping,stopped" --query 'Reservations[].Instances[].InstanceId' --output text
if ($instances) {
    $ids = $instances -split '\s+'
    aws ec2 terminate-instances --instance-ids @ids | Out-Null
    Write-Host "terminating $instances"
}
$dbs = (TryAws rds describe-db-instances --query "DBInstances[?starts_with(DBInstanceIdentifier, '$Prefix-')].DBInstanceIdentifier" --output text) -split '\s+' | Where-Object { $_ }
foreach ($db in $dbs) {
    aws rds delete-db-instance --db-instance-identifier $db --skip-final-snapshot --delete-automated-backups | Out-Null
    Write-Host "deleting $db"
}
if ($instances) { aws ec2 wait instance-terminated --instance-ids @ids }
foreach ($db in $dbs) { aws rds wait db-instance-deleted --db-instance-identifier $db }
aws rds delete-db-subnet-group --db-subnet-group-name "$Prefix-subnets" 2>$null
$vpc = TryAws ec2 describe-vpcs --filters "Name=isDefault,Values=true" --query 'Vpcs[0].VpcId' --output text
foreach ($sg in "$Prefix-db", "$Prefix-app") {
    $id = TryAws ec2 describe-security-groups --filters "Name=vpc-id,Values=$vpc" "Name=group-name,Values=$sg" --query 'SecurityGroups[0].GroupId' --output text
    if ($id -and $id -ne 'None') { aws ec2 delete-security-group --group-id $id; Write-Host "deleted $sg" }
}
$role = "$Prefix-ec2"
aws iam remove-role-from-instance-profile --instance-profile-name $role --role-name $role 2>$null
aws iam delete-instance-profile --instance-profile-name $role 2>$null
aws iam delete-role-policy --role-name $role --policy-name "$Prefix-databases" 2>$null
aws iam detach-role-policy --role-name $role --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore 2>$null
aws iam delete-role --role-name $role 2>$null
Remove-Item (Join-Path $HOME '.ocm-test-env.json') -ErrorAction SilentlyContinue
Write-Host 'Test environment removed.'
