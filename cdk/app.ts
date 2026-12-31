// The whole AWS side of on-crash-standby in one stack. Settings: ../ocs.config.json
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import * as cdk from 'aws-cdk-lib';
import { aws_autoscaling as asg, aws_cloudwatch as cw, aws_cloudwatch_actions as cwa, aws_dynamodb as ddb, aws_ec2 as ec2,
  aws_iam as iam, aws_kms as kms, aws_s3_assets as assets, aws_secretsmanager as sm, aws_sns as sns,
  aws_sns_subscriptions as subs, aws_ssm as ssm } from 'aws-cdk-lib';

const root = fileURLToPath(new URL('..', import.meta.url));
const c = JSON.parse(readFileSync(process.env.OCS_CONFIG ?? `${root}ocs.config.json`, 'utf8'));
const pubkey = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;
const need = (ok: boolean, what: string) => { if (!ok) throw new Error(`ocs.config.json: ${what}`); };
need(/^[a-z][a-z0-9-]{0,15}$/.test(c.name) && !['setup', 'assets'].includes(c.name), 'name: 1-16 characters a-z, 0-9 and -, for example my-validator');
need(/^\d{12}$/.test(c.account), 'account must be your 12-digit AWS account number');
need(pubkey.test(c.voteAccount) && pubkey.test(c.stakedIdentity), 'voteAccount and stakedIdentity must be public keys');
need(Array.isArray(c.rpc) && c.rpc.length >= 2 && c.rpc.every((u: string) => /^https?:\/\/[^\s,]+$/.test(u)), 'rpc needs at least two URLs');
need((c.rpcBackup ?? []).every((u: string) => /^https?:\/\/[^\s,]+$/.test(u)), 'rpcBackup must be a list of URLs');   // asked every 30 s, every second when something looks wrong
need(c.snapshotSources?.length >= 1 && c.snapshotSources.every((s: string) => /^[0-9.]+:\d+$/.test(s)), 'snapshotSources needs at least one IP:PORT');
need(c.entrypoints?.length >= 1 && c.entrypoints.every((s: string) => /^[A-Za-z0-9.-]+:\d+$/.test(s)), 'entrypoints must be HOST:PORT');
need(c.instanceTypes?.length >= 1 && c.zones?.length >= 1, 'instanceTypes and zones must not be empty');

// our own list of zones: no lookup in the account needed
class Ocs extends cdk.Stack { get availabilityZones() { return c.zones.map((z: string) => c.region + z); } }
const n = `ocs-${c.name}`;      // every name in AWS starts with this
const app = new cdk.App();
const stack = new Ocs(app, n, {
  env: { account: c.account, region: c.region },
  description: `on-crash-standby for validator ${c.name}`,
  synthesizer: new cdk.CliCredentialsStackSynthesizer({ fileAssetsBucketName: `ocs-assets-${c.account}-${c.region}` }),
  permissionsBoundary: cdk.PermissionsBoundary.fromName(`ocs-boundary-${c.region}`),
});
cdk.Tags.of(stack).add('project', 'ocs'); cdk.Tags.of(stack).add('ocs-name', c.name);
const destroy = cdk.RemovalPolicy.DESTROY;

const vpc = new ec2.Vpc(stack, 'Vpc', {
  ipAddresses: ec2.IpAddresses.cidr('10.77.0.0/16'), natGateways: 0, restrictDefaultSecurityGroup: false,
  maxAzs: c.zones.length,
  subnetConfiguration: [{ name: 'public', subnetType: ec2.SubnetType.PUBLIC, cidrMask: 24, mapPublicIpOnLaunch: true }],
});
const quiet = new ec2.SecurityGroup(stack, 'NoIncoming', { vpc, description: 'ocs watcher and image builder: nothing may connect' });
// No SSH. All UDP is open in both directions, because AWS then does not track connections (a validator has too many).
const serverSg = new ec2.SecurityGroup(stack, 'ServerSg', { vpc, description: 'ocs emergency server' });
serverSg.addIngressRule(ec2.Peer.anyIpv4(), ec2.Port.allUdp(), 'gossip, turbine, repair, TPU');
serverSg.addIngressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(8001), 'gossip IP echo');

const table = new ddb.Table(stack, 'Table', { tableName: n, partitionKey: { name: 'id', type: ddb.AttributeType.STRING },
  billingMode: ddb.BillingMode.PAY_PER_REQUEST, timeToLiveAttribute: 'expires', removalPolicy: destroy });
const topic = new sns.Topic(stack, 'Alerts', { topicName: `${n}-alerts` });
if (c.alertEmail) topic.addSubscription(new subs.EmailSubscription(c.alertEmail));

const role = (name: string) => new iam.Role(stack, name, { roleName: name, assumedBy: new iam.ServicePrincipal('ec2.amazonaws.com') });
const allow = (r: iam.Role, actions: string[], resources: string[], conditions?: object) =>
  r.addToPolicy(new iam.PolicyStatement({ actions, resources, conditions }));
const serverRole = role(`${n}-server`), watcherRole = role(`${n}-watcher`), builderRole = role(`${n}-builder`);

// The staked key: only the emergency server can read it, not the watcher and not the deploy role.
const key = new kms.Key(stack, 'KeyKey', { description: `${n}: encrypts the staked key`, enableKeyRotation: true, removalPolicy: destroy });
const secret = new sm.Secret(stack, 'StakedKey', { secretName: `${n}-staked-key`, encryptionKey: key, removalPolicy: destroy,
  description: 'Staked identity. Filled by: ocs put-key' });
// Storing a secret needs the encryption key too. Reading the staked key back is still refused, by the policy below.
key.addToResourcePolicy(new iam.PolicyStatement({ actions: ['kms:GenerateDataKey', 'kms:Decrypt'], resources: ['*'],
  principals: ['ocs-cfn-exec', 'ocs-deploy'].map(r => new iam.ArnPrincipal(`arn:aws:iam::${c.account}:role/${r}-${c.region}`)),
  conditions: { StringEquals: { 'kms:ViaService': `secretsmanager.${c.region}.amazonaws.com` } } }));
secret.grantRead(serverRole);
secret.addToResourcePolicy(new iam.PolicyStatement({ effect: iam.Effect.DENY, principals: [new iam.AnyPrincipal()],
  actions: ['secretsmanager:GetSecretValue'], resources: ['*'], conditions: { ArnNotEquals: { 'aws:PrincipalArn': serverRole.roleArn } } }));
allow(serverRole, ['dynamodb:GetItem'], [table.tableArn]);
allow(serverRole, ['dynamodb:UpdateItem'], [table.tableArn], { 'ForAllValues:StringEquals': { 'dynamodb:LeadingKeys': ['server', 'claim', 'drill'] } });

// Emergency server. The watcher takes the image from this parameter, so a new image needs no new deployment.
const image = new ssm.StringParameter(stack, 'Image', { parameterName: `/ocs/${c.name}/image`, stringValue: 'none',
  description: 'Image of the emergency server. Written by: ocs build-image' });
const settings = ec2.UserData.custom([ `REGION=${c.region}`, `TABLE=${table.tableName}`, `SECRET=${secret.secretArn}`, `VOTE_ACCOUNT=${c.voteAccount}`,
  `STAKED_IDENTITY=${c.stakedIdentity}`, `ENTRYPOINTS=${c.entrypoints.join(',')}`, `SNAPSHOT_SOURCES=${c.snapshotSources.join(',')}`, `RPC=${[...c.rpc, ...(c.rpcBackup ?? [])].join(',')}`, '' ].join('\n'));
const disk = (gb: number, fast = false): ec2.BlockDevice[] => [{ deviceName: '/dev/sda1', volume: ec2.BlockDeviceVolume.ebs(gb, {
  volumeType: ec2.EbsDeviceVolumeType.GP3, encrypted: undefined, deleteOnTermination: true, ...(fast ? { iops: 16000, throughput: 1000 } : {}) }) }];
const server = new ec2.LaunchTemplate(stack, 'Server', {
  launchTemplateName: `${n}-server`,
  securityGroup: serverSg, role: serverRole, userData: settings, blockDevices: disk(40, true), requireImdsv2: true,
  instanceInitiatedShutdownBehavior: ec2.InstanceInitiatedShutdownBehavior.TERMINATE,
});

// Image builder, one template per mode and zone. Complete templates: the deploy role may not change anything when it
// starts one. Started by: ocs build-image
const imageFiles = new assets.Asset(stack, 'ImageFiles', { path: `${root}image` });
imageFiles.grantRead(builderRole);
for (const mode of ['standard', 'fast']) {
  const u = ec2.UserData.forLinux();
  u.addCommands('shutdown -h +55', 'exec > /dev/console 2>&1', 'trap \'set +x; echo "OCS-BUILD-""FAILED at line $LINENO"; sleep 45; poweroff\' ERR', 'set -Eex', 'export DEBIAN_FRONTEND=noninteractive HOME=/root',
    'apt-get -qq update; apt-get -qq install -y git make gcc-13 g++-13 curl python3-boto3 >/dev/null', 'mkdir -p /opt/ocs/image',
    `python3 -c "import boto3; boto3.client('s3', region_name='${c.region}').download_file('${imageFiles.s3BucketName}', '${imageFiles.s3ObjectKey}', '/root/image.zip')"`,
    'python3 -m zipfile -e /root/image.zip /opt/ocs/image; rm /root/image.zip; chmod +x /opt/ocs/image/*.sh /opt/ocs/image/boot/*.sh /opt/ocs/image/boot/ocs-*',
    `/opt/ocs/image/compile.sh ${mode} /opt/ocs/firedancer`, '/opt/ocs/image/boot/install.sh',
    'rm -f /etc/ssh/ssh_host_* /root/.ssh/authorized_keys /home/*/.ssh/authorized_keys', 'cloud-init clean --logs --machine-id',
    'set +x; echo "OCS-BUILD-""OK"; sync; sleep 45; shutdown -c; poweroff');
  vpc.publicSubnets.forEach((subnet, i) => {
  const t = new ec2.LaunchTemplate(stack, `Builder-${mode}-${i}`, {
    launchTemplateName: `${n}-builder-${mode}-${i}`, instanceType: new ec2.InstanceType('c7i.8xlarge'),
    machineImage: ec2.MachineImage.fromSsmParameter('/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id'),
    securityGroup: quiet, role: builderRole, userData: u, blockDevices: disk(30), requireImdsv2: true,
    instanceInitiatedShutdownBehavior: ec2.InstanceInitiatedShutdownBehavior.STOP,
  });
  const l1 = t.node.defaultChild as ec2.CfnLaunchTemplate;
  l1.addPropertyDeletionOverride('LaunchTemplateData.SecurityGroupIds');
  l1.addPropertyOverride('LaunchTemplateData.NetworkInterfaces', [{ DeviceIndex: 0, SubnetId: subnet.subnetId, Groups: [quiet.securityGroupId], AssociatePublicIpAddress: true, DeleteOnTermination: true }]);
  cdk.Tags.of(t).add('ocs', 'builder'); cdk.Tags.of(t).add('Name', `${n}-image-build`);
  });
}

// Watcher: one very small server; the auto scaling group replaces it if it dies.
const code = new assets.Asset(stack, 'WatcherCode', { path: `${root}watcher`, exclude: ['__pycache__', '*.pyc'] });
code.grantRead(watcherRole);
const watcherConfig = JSON.stringify({ name: c.name, region: c.region, table: table.tableName, topic: topic.topicArn, vote: c.voteAccount, rpc: c.rpc, rpcBackup: c.rpcBackup ?? [],
  template: server.launchTemplateId, image: image.parameterName, types: c.instanceTypes, subnets: vpc.publicSubnets.map(s => s.subnetId), maxOrdersPerDay: c.maxOrdersPerDay ?? 3 });
const boot = ec2.UserData.forLinux();
boot.addCommands('set -ex', '# 512 MB is enough for the watcher, but not for the package manager',
  'dd if=/dev/zero of=/swap bs=1M count=1024 status=none; chmod 600 /swap; mkswap /swap; swapon /swap', 'dnf -y -q install python3-boto3 unzip', 'mkdir -p /opt/ocs/watcher /etc/ocs');
boot.addS3DownloadCommand({ bucket: code.bucket, bucketKey: code.s3ObjectKey, localFile: '/tmp/w.zip' });
boot.addCommands('unzip -qo /tmp/w.zip -d /opt/ocs/watcher', `cat > /etc/ocs/watcher.json <<'OCS'\n${watcherConfig}\nOCS`,
  'cp /opt/ocs/watcher/ocs-watcher.service /etc/systemd/system/', 'systemctl daemon-reload', 'systemctl enable --now ocs-watcher');
allow(watcherRole, ['dynamodb:GetItem', 'dynamodb:PutItem', 'dynamodb:UpdateItem', 'dynamodb:DeleteItem', 'dynamodb:ConditionCheckItem'], [table.tableArn]);
topic.grantPublish(watcherRole);
allow(watcherRole, ['cloudwatch:PutMetricData'], ['*'], { StringEquals: { 'cloudwatch:namespace': 'ocs' } });
allow(watcherRole, ['ec2:DescribeInstances'], ['*']);
allow(watcherRole, ['ssm:GetParameter'], [image.parameterArn]);
// may start servers only from the emergency template, only with an ocs image
const arn = (what: string) => `arn:aws:ec2:${c.region}:${c.account}:${what}`;
const fromTemplate = { ArnEquals: { 'ec2:LaunchTemplate': arn(`launch-template/${server.launchTemplateId}`) } };
allow(watcherRole, ['ec2:RunInstances'], [arn('instance/*'), arn('volume/*'), arn('network-interface/*'), arn('launch-template/*'), arn(`security-group/${serverSg.securityGroupId}`),
  ...vpc.publicSubnets.map(s => arn(`subnet/${s.subnetId}`))], fromTemplate);
allow(watcherRole, ['ec2:RunInstances'], [`arn:aws:ec2:${c.region}::image/*`], { StringLike: { 'aws:ResourceTag/ocs': '*' } });
allow(watcherRole, ['ec2:CreateTags'], [arn('*/*')], { StringEquals: { 'ec2:CreateAction': 'RunInstances' } });
allow(watcherRole, ['ec2:TerminateInstances'], [arn('instance/*')], { StringEquals: { 'aws:ResourceTag/ocs': 'server', 'aws:ResourceTag/ocs-name': c.name } });
allow(watcherRole, ['iam:PassRole'], [serverRole.roleArn]);
const watcherTemplate = new ec2.LaunchTemplate(stack, 'Watcher', {
  launchTemplateName: `${n}-watcher`, instanceType: new ec2.InstanceType('t4g.nano'), role: watcherRole, securityGroup: quiet, userData: boot, requireImdsv2: true,
  machineImage: ec2.MachineImage.latestAmazonLinux2023({ cpuType: ec2.AmazonLinuxCpuType.ARM_64 }),
});
const group = new asg.AutoScalingGroup(stack, 'WatcherGroup', { vpc, launchTemplate: watcherTemplate, minCapacity: 1, maxCapacity: 1,
  updatePolicy: asg.UpdatePolicy.rollingUpdate({ minInstancesInService: 0 }) });
cdk.Tags.of(group).add('Name', `${n}-watcher`);
const alarm = new cw.Alarm(stack, 'WatcherSilent', { alarmName: `${n}-watcher-silent`, alarmDescription: `The OCS watcher of ${c.name} stopped reporting: nobody is watching this validator.`,
  metric: new cw.Metric({ namespace: 'ocs', metricName: 'Alive', dimensionsMap: { name: c.name }, period: cdk.Duration.minutes(1), statistic: 'Sum' }),
  threshold: 1, comparisonOperator: cw.ComparisonOperator.LESS_THAN_THRESHOLD, evaluationPeriods: 5, treatMissingData: cw.TreatMissingData.BREACHING });
alarm.addAlarmAction(new cwa.SnsAction(topic)); alarm.addOkAction(new cwa.SnsAction(topic));

new cdk.CfnOutput(stack, 'SecretArn', { value: secret.secretArn });
new cdk.CfnOutput(stack, 'Zones', { value: String(vpc.publicSubnets.length) });
