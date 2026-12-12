/** Validate bounded scene indices before handing them to fixed-size numerical arrays. */
export function validateScene(data,snapshotId){
  if(data?.snapshotId!==snapshotId||!/^[a-f0-9]{64}$/.test(data.sceneToken)||!Array.isArray(data.files)||data.files.length>4000||!Array.isArray(data.groups)||data.groups.length>64||!Array.isArray(data.edges)||data.edges.length>24000||!Array.isArray(data.links)||data.links.length>4096)throw Error('Некорректная компактная карта.');
  const ids=new Set();
  for(const group of data.groups){if(typeof group?.id!=='string'||typeof group?.label!=='string'||ids.has(group.id))throw Error('Некорректные проекты карты.');ids.add(group.id);}
  ids.clear();
  for(const file of data.files){if(typeof file?.id!=='string'||ids.has(file.id)||!Number.isInteger(file.g)||file.g<0||file.g>=data.groups.length)throw Error('Некорректные файлы карты.');ids.add(file.id);}
  for(const [rows,count]of [[data.edges,data.files.length],[data.links,data.groups.length]]){
    for(const row of rows)if(!Array.isArray(row)||row.length!==3||!Number.isInteger(row[0])||!Number.isInteger(row[1])||row[0]<0||row[1]<0||row[0]>=count||row[1]>=count||!Number.isFinite(row[2])||row[2]<=0)throw Error('Некорректные связи карты.');
  }
  return data;
}
