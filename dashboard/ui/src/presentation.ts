export function newestTwo<T extends {id:string}>(items:T[],item:T):T[]{
 return [...items.filter(x=>x.id!==item.id),item].slice(-2);
}
export function approachLevel(current:number,target:number){
 return current===target?current:current+Math.sign(target-current);
}
