# Deploy

One ECS and one private RDS MySQL 8, both in VPC `ycishk-mbdatahub`.

## ECS

`ecs.g8y.large`, Alibaba Cloud Linux 4, `aarch64`. Hostname `iZj6ci7dldl5ue013mru9vZ`. Private address `192.168.0.103`. EIP `47.76.57.198`. `ssh ycishk-mbdatahub` logs in as `root`.

MySQL client 8.0.46 is installed. Docker is not.

## RDS

MySQL 8, private host `rm-3nsb675s1y04ph64f.mysql.cnhk.rds.aliyuncs.com`, port 3306, address `192.168.0.104`. No public endpoint. The high-privilege account is `ycishk_mbdatahub`. Connect the app to this host. The database proxy was turned on in the console. Leave it off.

`scripts/init-mysql.sql` has been applied from the ECS. Databases `hub_raw`, `hub_core`, `hub_ops`, and `hub_analytics` exist. Users `hub_migrate`, `hub_sync`, `hub_api`, `hub_auth`, `hub_admin`, and `hub_analytics` exist. `hub_migrate` has ALL plus GRANT OPTION.

Do not run `hub seed`. Do not start the scheduler.
